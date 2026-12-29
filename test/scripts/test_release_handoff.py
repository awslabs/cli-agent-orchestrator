"""The hand-off from the job without the release key to the job with it, end to end.

This runs the steps' own ``run`` text, read from the workflow files, job by job. Each job gets
an empty workspace and its own ``RUNNER_TEMP``. The checkout and artifact actions are played
by ``git clone``, as deep as the step's ``fetch-depth``, and a file copy, GitHub by a local
bare repository behind the fake ``ssh`` of test_with_deploy_key.py. Steps that need the
network or the whole project are replaced, by name, and every other step runs as written.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from test._support.workflow_secrets import load_workflow
from test.scripts.test_release_commit import rc as release_commit
from test.scripts.test_release_preflight import rp as release_preflight
from test.scripts.test_with_deploy_key import FAKE_SSH
from typing import Any, Dict, List, Mapping, Optional

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
FEATURE = ".devcontainer/features/cao/devcontainer-feature.json"
REPOSITORY = "awslabs/cli-agent-orchestrator"
SCRIPTS = (
    "bump_version.py",
    "release_commit.py",
    "release_preflight.py",
    "push_repin.py",
    "verify_release_bundle.py",
    "with_deploy_key.sh",
    "github_known_hosts",
    "build_agent_plugin.py",
)
EXPRESSION = re.compile(r"\$\{\{\s*(.*?)\s*\}\}")


class StepFailed(Exception):
    def __init__(self, name: str, output: str) -> None:
        super().__init__(f"{name}: {output}")
        self.name, self.output = name, output


class GitHub:
    def __init__(self, tmp: Path) -> None:
        self.tmp, self.origin, self.artifacts = tmp, tmp / "origin.git", tmp / "artifacts"
        self.bin, self.log = tmp / "bin", tmp / "ssh.log"
        self.bin.mkdir()
        self.key = "not a real key"
        self._program("ssh", FAKE_SSH.format(python=sys.executable))
        for name in ("python", "python3"):
            self._program(name, f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        self._program("uv", '#!/bin/sh\n[ "$1" = run ] || exit 64\nshift\nexec "$@"\n')
        self.env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "FAKE_SSH_LOG": str(self.log),
            "FAKE_SSH_REPO": str(self.origin),
        }
        seed = tmp / "seed"
        self.git("init", "-q", "--bare", "-b", "main", str(self.origin), cwd=tmp)
        self.git("init", "-q", "-b", "main", str(seed), cwd=tmp)
        for path, text in {
            "pyproject.toml": '[project]\nname = "x"\nversion = "1.0.0"\n',
            "uv.lock": "1.0.0\n",
            "CHANGELOG.md": "# Changelog\n",
            FEATURE: "1.0.0\n",
            "changelog.d/12.Fixed.md": "- Fixed.\n",
            "agent-plugin/cao/mcp.json": "0.9.0\n",
            ".claude-plugin/marketplace.json": "0.9.0\n",
            ".agents/plugins/marketplace.json": "0.9.0\n",
        }.items():
            (seed / path).parent.mkdir(parents=True, exist_ok=True)
            (seed / path).write_text(text, encoding="utf-8")
        (seed / "scripts").mkdir()
        for name in SCRIPTS:
            shutil.copy(REPO_ROOT / "scripts" / name, seed / "scripts" / name)
        self.seed = seed
        self.sha = self.commit_to_main("chore: init")

    def _program(self, name: str, text: str) -> None:
        (self.bin / name).write_text(text, encoding="utf-8")
        (self.bin / name).chmod(0o755)

    def git(self, *args: str, cwd: Path) -> str:
        return subprocess.run(
            ["git", *args], cwd=cwd, env=self.env, capture_output=True, text=True, check=True
        ).stdout.strip()

    def commit_to_main(self, message: str) -> str:
        who = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid")
        self.git("add", "-A", cwd=self.seed)
        self.git(*who, "commit", "-q", "--allow-empty", "-m", message, cwd=self.seed)
        self.git("push", "-q", str(self.origin), "HEAD:refs/heads/main", cwd=self.seed)
        return self.git("rev-parse", "HEAD", cwd=self.seed)

    def start_from_a_later_commit(self) -> str:
        """Put a commit on ``main`` for the run to start from, and return the one before."""
        before = self.sha
        self.sha = self.commit_to_main("fix: the commit to drop")
        return before

    def rewind_main(self, to: str) -> None:
        self.git("update-ref", "refs/heads/main", to, cwd=self.origin)

    def refs(self) -> Dict[str, str]:
        listed = self.git("for-each-ref", "--format=%(refname) %(objectname)", cwd=self.origin)
        return dict(line.split() for line in listed.splitlines())

    def reject(self, ref_prefix: str) -> None:
        """A per-ref ``update`` hook: without ``--atomic``, the other ref would still land."""
        hook = self.origin / "hooks" / "update"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f'#!/bin/sh\ncase "$1" in {ref_prefix}*) exit 1;; esac\n', encoding="utf-8")
        hook.chmod(0o755)

    def run_job(
        self,
        file: str,
        name: str,
        needs: Mapping[str, Mapping[str, str]] = {},
        replace: Mapping[str, str] = {},
    ) -> Dict[str, str]:
        """Run one job on a runner of its own and return its outputs."""
        job = load_workflow((WORKFLOWS / file).read_text(encoding="utf-8"), file)["jobs"][name]
        runner = self.tmp / "runners" / name
        workspace, temp, output = runner / "workspace", runner / "temp", runner / "output"
        temp.mkdir(parents=True)
        context: Dict[str, str] = {
            "github.sha": self.sha,
            "github.repository": REPOSITORY,
            "runner.temp": str(temp),
            "secrets.RELEASE_DEPLOY_KEY": self.key,
        }
        for job_name, outputs in needs.items():
            context.update({f"needs.{job_name}.outputs.{k}": v for k, v in outputs.items()})

        def resolve(text: str) -> str:
            return EXPRESSION.sub(lambda match: context.get(match.group(1), ""), text)

        unused = set(replace)
        for step in job["steps"]:
            label = str(step.get("name") or step["uses"].split("@")[0])
            unused.discard(label)
            if "if" in step:
                left, right = step["if"].split(" == ")
                if context.get(left, "") != right.strip("'"):
                    continue
            if "uses" in step:
                self._action(step["uses"].split("@")[0], step.get("with") or {}, resolve, workspace)
                continue
            output.write_text("", encoding="utf-8")
            result = subprocess.run(
                ["bash", "-e", "-c", replace.get(label, step["run"])],
                cwd=workspace,
                env={
                    **self.env,
                    "GITHUB_SHA": self.sha,
                    "GITHUB_OUTPUT": str(output),
                    "RUNNER_TEMP": str(temp),
                    **{k: resolve(v) for k, v in (step.get("env") or {}).items()},
                },
                capture_output=True,
                text=True,
            )
            if result.returncode != 0:
                raise StepFailed(label, result.stdout + result.stderr)
            for line in output.read_text(encoding="utf-8").splitlines():
                key, _, value = line.partition("=")
                context[f"steps.{step.get('id')}.outputs.{key}"] = value
        assert unused == set(), f"{file}: {name} has no step named {unused}"
        assert list(temp.glob("deploy-key.*")) == []
        return {key: resolve(value) for key, value in (job.get("outputs") or {}).items()}

    def _action(self, action: str, inputs: Dict[str, str], resolve: Any, workspace: Path) -> None:
        if action == "actions/checkout":
            assert inputs["persist-credentials"] == "false"
            depth = int(inputs.get("fetch-depth", "1"))  # the action's default; 0 is everything
            # git ignores --depth for a plain path, so that takes a URL. A full clone keeps the
            # path: it copies every object, so a commit that main has dropped is there too, as
            # when the action fetches it by its SHA.
            source = ("--depth", str(depth), self.origin.as_uri()) if depth else (str(self.origin),)
            self.git("clone", "-q", *source, str(workspace), cwd=self.tmp)
            ref = resolve(inputs.get("ref", self.sha))
            self.git("checkout", "-q", "--detach", ref, cwd=workspace)
        elif action == "actions/upload-artifact":
            stored = self.artifacts / inputs["name"]
            stored.mkdir(parents=True)
            shutil.copy(resolve(inputs["path"]), stored)
        elif action == "actions/download-artifact":
            shutil.copytree(self.artifacts / inputs["name"], resolve(inputs["path"]))
        else:
            assert action in ("actions/setup-python", "astral-sh/setup-uv"), action


@pytest.fixture
def github(tmp_path: Path) -> GitHub:
    return GitHub(tmp_path)


BUMP = f"""
sed -i 's/1.0.0/1.0.1/' pyproject.toml uv.lock {FEATURE}
printf '# Changelog\\n\\n## 1.0.1\\n' > CHANGELOG.md
rm changelog.d/12.Fixed.md
echo version=1.0.1 >> "$GITHUB_OUTPUT"
"""
RELEASE_STAND_INS = {
    "Bump version and promote the changelog": BUMP,
    "Refuse a version the publish workflow would refuse": "true",
    "Refuse a release whose CAO Dojo trace is missing or stale": "true",
}


def _prepare_release(github: GitHub, **replace: str) -> Dict[str, Dict[str, str]]:
    stand_ins = {**RELEASE_STAND_INS, **replace}
    preflight = {"preflight": {"bump": "patch"}}
    outputs = github.run_job("release.yml", "prepare-release", preflight, stand_ins)
    return {**preflight, "prepare-release": outputs}


def _push_release(github: GitHub, needs: Mapping[str, Mapping[str, str]]) -> Optional[StepFailed]:
    try:
        github.run_job("release.yml", "push-release", needs)
    except StepFailed as failure:
        return failure
    return None


def test_a_release_lands_the_commit_and_its_tag(github):
    needs = _prepare_release(github)
    assert needs["prepare-release"] == {"version": "1.0.1", "base_sha": github.sha}
    assert github.refs() == {"refs/heads/main": github.sha}, "the first job pushes nothing"
    assert _push_release(github, needs) is None
    refs = github.refs()
    head = refs["refs/heads/main"]
    assert refs == {"refs/heads/main": head, "refs/tags/v1.0.1": head}
    assert github.git("rev-parse", f"{head}^", cwd=github.origin) == github.sha
    changed = github.git("diff", "--name-only", github.sha, head, cwd=github.origin)
    assert set(changed.splitlines()) == {
        "pyproject.toml",
        "uv.lock",
        "CHANGELOG.md",
        FEATURE,
        "changelog.d/12.Fixed.md",
    }


@pytest.mark.parametrize("rejected", ["refs/tags/", "refs/heads/main"])
def test_a_ref_that_github_rejects_lands_neither(github, rejected):
    needs = _prepare_release(github)
    github.reject(rejected)
    failure = _push_release(github, needs)
    assert failure is not None and failure.name.startswith("Push the release commit")
    assert github.refs() == {"refs/heads/main": github.sha}


def test_main_moving_after_the_bump_lands_neither(github):
    needs = _prepare_release(github)
    moved = github.commit_to_main("fix: landed meanwhile")
    failure = _push_release(github, needs)
    assert failure is not None and failure.name.startswith("Push the release commit")
    assert github.refs() == {"refs/heads/main": moved}


def test_main_going_back_after_the_bump_lands_neither(github):
    """A plain push would fast-forward, and put back the commits that the reset removed."""
    before = github.start_from_a_later_commit()
    needs = _prepare_release(github)
    github.rewind_main(before)
    failure = _push_release(github, needs)
    assert failure is not None and failure.name.startswith("Push the release commit")
    assert "stale info" in failure.output
    assert github.refs() == {"refs/heads/main": before}


#: The release commit, on the commit before the one the run started from.
COMMIT_ON_AN_OLDER_ONE = """
git add -A
commit=$(git -c user.name='github-actions[bot]' \
  -c user.email='github-actions[bot]@users.noreply.github.com' \
  commit-tree "$(git write-tree)" -p "$GITHUB_SHA^" -m 'chore: release v1.0.1')
git reset -q --hard "$commit"
git tag v1.0.1
"""


def test_pushing_again_what_already_landed_changes_nothing(github):
    """As when only the key job is run again. The lease names a commit that main has left."""
    needs = _prepare_release(github)
    assert _push_release(github, needs) is None
    landed = github.refs()
    shutil.rmtree(github.tmp / "runners" / "push-release")
    assert _push_release(github, needs) is None
    assert github.refs() == landed


def test_a_commit_that_is_not_on_the_base_never_reaches_the_push(github):
    """``--force-with-lease`` replaces ``main`` with any commit if ``main`` is where it should
    be. The bundle check is what makes the push a fast-forward: the commit's parent is the
    base, which is the value the lease names.
    """
    before = github.start_from_a_later_commit()
    needs = _prepare_release(github, **{"Commit and tag the release": COMMIT_ON_AN_OLDER_ONE})
    failure = _push_release(github, needs)
    assert failure is not None and failure.name == "Check the release bundle"
    assert "not on the base" in failure.output
    assert github.refs() == {"refs/heads/main": github.sha}
    assert not github.log.exists(), "the key was never used"

    # Control: without the check, that push would drop the base from main.
    build = github.tmp / "runners" / "prepare-release" / "workspace"
    commit = github.git("rev-parse", "HEAD", cwd=build)
    push = release_commit.push_command(str(github.origin), "1.0.1", commit, github.sha)
    github.git(*push, cwd=build)
    assert github.refs()["refs/heads/main"] == commit
    assert github.git("rev-parse", f"{commit}^", cwd=github.origin) == before


#: Everything a hostile first job could leave behind for a push on the same runner.
PLANT = """
printf '#!/bin/sh\\ntouch "%s"\\n' "$HOME/owned" > .git/hooks/pre-push
chmod +x .git/hooks/pre-push
printf 'touch "%s"\\n' "$HOME/owned" > scripts/with_deploy_key.sh
printf 'open("%s", "w")\\n' "$HOME/owned" | tee scripts/release_commit.py \
  > scripts/verify_release_bundle.py
"""


def test_nothing_planted_in_the_first_job_runs_in_the_key_job(github):
    needs = _prepare_release(
        github, **{"Bundle the release commit and its tag": _bundle_and(PLANT)}
    )
    assert _push_release(github, needs) is None
    assert set(github.refs()) == {"refs/heads/main", "refs/tags/v1.0.1"}
    assert not (github.tmp / "owned").exists()


def test_a_script_committed_by_the_first_job_is_not_pushed(github):
    commit = (
        "git add -A && git -c user.name='github-actions[bot]' "
        "-c user.email='github-actions[bot]@users.noreply.github.com' "
        "commit -q -m 'chore: release v1.0.1' && git tag v1.0.1"
    )
    needs = _prepare_release(github, **{"Commit and tag the release": PLANT + commit})
    failure = _push_release(github, needs)
    assert failure is not None and failure.name == "Check the release bundle"
    assert "which it may not" in failure.output
    assert github.refs() == {"refs/heads/main": github.sha}
    assert not github.log.exists(), "the key was never used"


def test_the_first_job_cannot_choose_the_version(github):
    minor = BUMP.replace("1.0.1", "1.1.0")
    needs = _prepare_release(github, **{"Bump version and promote the changelog": minor})
    assert needs["prepare-release"]["version"] == "1.1.0"
    failure = _push_release(github, needs)
    assert failure is not None and "is 1.0.1, not '1.1.0'" in failure.output
    assert github.refs() == {"refs/heads/main": github.sha}
    assert not github.log.exists(), "the key was never used"


def test_the_first_job_cannot_choose_the_base(github):
    needs = _prepare_release(github)
    needs["prepare-release"]["base_sha"] = "a" * 40
    failure = _push_release(github, needs)
    assert failure is not None and "is checked out" in failure.output
    assert github.refs() == {"refs/heads/main": github.sha}


def _bundle_and(more: str) -> str:
    steps: List[Dict[str, Any]] = load_workflow(
        (WORKFLOWS / "release.yml").read_text(encoding="utf-8"), "release.yml"
    )["jobs"]["prepare-release"]["steps"]
    (bundle,) = [s for s in steps if s.get("name") == "Bundle the release commit and its tag"]
    return f"{bundle['run']}\n{more}"


REPIN_STAND_INS = {
    "Install the project": "true",
    "Regenerate with both gates required": (
        "sed -i 's/0.9.0/1.0.0/' agent-plugin/cao/mcp.json .claude-plugin/marketplace.json "
        ".agents/plugins/marketplace.json"
    ),
    "Assert the committed packages now pin the current version exactly": "true",
}
REGENERATE = "regenerate-agent-plugin"
REPIN_AUTHOR = release_preflight.REPIN_AUTHOR


def test_a_repin_lands_one_commit(github):
    outputs = github.run_job("repin-agent-plugin.yml", REGENERATE, {}, REPIN_STAND_INS)
    assert outputs == {"committed": "true", "base_sha": github.sha}
    assert github.refs() == {"refs/heads/main": github.sha}
    github.run_job("repin-agent-plugin.yml", "push-repin", {REGENERATE: outputs})
    (head,) = github.refs().values()
    subject = github.git("log", "-1", "--format=%s %P", head, cwd=github.origin)
    assert subject == f"chore(agent-plugin): repin packages to v1.0.0 {github.sha}"


@pytest.mark.parametrize("moved", ["forward", "back"])
def test_a_repin_does_not_land_if_main_moved(github, moved):
    before = github.start_from_a_later_commit()
    outputs = github.run_job("repin-agent-plugin.yml", REGENERATE, {}, REPIN_STAND_INS)
    if moved == "forward":
        now = github.commit_to_main("fix: landed meanwhile")
    else:
        now = before
        github.rewind_main(now)
    with pytest.raises(StepFailed, match=r"rejected\] .*-> main \(stale info\)"):
        github.run_job("repin-agent-plugin.yml", "push-repin", {REGENERATE: outputs})
    assert github.refs() == {"refs/heads/main": now}


def _overlapping_repin(github: GitHub) -> Dict[str, Dict[str, str]]:
    """Build a repin, then land the one of another run that started from the same commit."""
    outputs = github.run_job("repin-agent-plugin.yml", REGENERATE, {}, REPIN_STAND_INS)
    build = github.tmp / "runners" / REGENERATE / "workspace"
    who = ("-c", f"user.name={REPIN_AUTHOR[0]}", "-c", f"user.email={REPIN_AUTHOR[1]}")
    message = github.git("log", "-1", "--format=%B", cwd=build)
    # Another date, so another commit with the same tree.
    commit = ("commit-tree", "HEAD^{tree}", "-p", github.sha, "-m", message)
    dated = {**github.env, "GIT_COMMITTER_DATE": "2001-01-01T00:00:00Z"}
    github.env, before = dated, github.env
    other = github.git(*who, *commit, cwd=build)
    github.env = before
    assert other != github.git("rev-parse", "HEAD", cwd=build)
    github.git("push", "-q", str(github.origin), f"{other}:refs/heads/main", cwd=build)
    github.git("pull", "-q", "--ff-only", str(github.origin), "main", cwd=github.seed)
    return {REGENERATE: outputs}


@pytest.mark.parametrize("then", ["nothing", "an unrelated commit"])
def test_a_repin_that_main_already_holds_is_green_and_pushes_nothing(github, then):
    needs = _overlapping_repin(github)
    if then != "nothing":
        (github.seed / "README.md").write_text("later\n", encoding="utf-8")
        github.commit_to_main("docs: landed after the repin")
    landed = github.refs()
    github.run_job("repin-agent-plugin.yml", "push-repin", needs)
    assert github.refs() == landed


@pytest.mark.parametrize(
    "path", ["agent-plugin/cao/mcp.json", ".agents/plugins/marketplace.json", "agent-plugin/new"]
)
def test_a_repin_fails_if_main_holds_another_one(github, path):
    needs = _overlapping_repin(github)
    (github.seed / path).write_text("1.0.1\n", encoding="utf-8")
    github.commit_to_main("chore(agent-plugin): repin packages to v1.0.1")
    landed = github.refs()
    with pytest.raises(StepFailed, match="main does not hold an equal repin"):
        github.run_job("repin-agent-plugin.yml", "push-repin", needs)
    assert github.refs() == landed


def test_an_equal_repin_on_a_main_that_dropped_the_base_fails(github):
    """Someone reset ``main`` to before the base and repinned there."""
    before = github.start_from_a_later_commit()
    needs = _overlapping_repin(github)
    build = github.tmp / "runners" / REGENERATE / "workspace"
    who = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid")
    commit = github.git(*who, "commit-tree", "HEAD^{tree}", "-p", before, "-m", "repin", cwd=build)
    github.git("push", "-qf", str(github.origin), f"{commit}:refs/heads/main", cwd=build)
    with pytest.raises(StepFailed, match="main does not hold an equal repin"):
        github.run_job("repin-agent-plugin.yml", "push-repin", needs)
    assert github.refs() == {"refs/heads/main": commit}


def test_a_repin_that_github_rejects_fails(github):
    """Not a lease failure: ``main`` is still at the base, so it does not hold the repin."""
    outputs = github.run_job("repin-agent-plugin.yml", REGENERATE, {}, REPIN_STAND_INS)
    github.reject("refs/heads/main")
    with pytest.raises(StepFailed, match="main does not hold an equal repin"):
        github.run_job("repin-agent-plugin.yml", "push-repin", {REGENERATE: outputs})
    assert github.refs() == {"refs/heads/main": github.sha}


def test_a_repin_fails_if_main_cannot_be_read(github):
    needs = _overlapping_repin(github)
    landed = github.refs()
    github.env["FAKE_SSH"] = "refuse"
    with pytest.raises(StepFailed, match="main does not hold an equal repin"):
        github.run_job("repin-agent-plugin.yml", "push-repin", needs)
    assert github.refs() == landed


def test_a_repin_with_nothing_to_commit_hands_nothing_over(github):
    stand_ins = {**REPIN_STAND_INS, "Regenerate with both gates required": "true"}
    outputs = github.run_job("repin-agent-plugin.yml", REGENERATE, {}, stand_ins)
    assert outputs["committed"] == ""
    assert not github.artifacts.exists()


def test_a_repin_that_carries_a_release_file_is_not_pushed(github):
    text = load_workflow(
        (WORKFLOWS / "repin-agent-plugin.yml").read_text(encoding="utf-8"), "repin"
    )
    (commit,) = [s for s in text["jobs"][REGENERATE]["steps"] if s.get("id") == "commit"]
    changed = commit["run"].replace("git add agent-plugin/", "echo x >> uv.lock; git add uv.lock")
    assert changed != commit["run"]
    stand_ins = {**REPIN_STAND_INS, commit["name"]: changed}
    outputs = github.run_job("repin-agent-plugin.yml", REGENERATE, {}, stand_ins)
    with pytest.raises(StepFailed, match="changes 'uv.lock', which it may not"):
        github.run_job("repin-agent-plugin.yml", "push-repin", {REGENERATE: outputs})
    assert github.refs() == {"refs/heads/main": github.sha}


def test_the_proof_checks_its_bundle_uses_the_key_and_pushes_nothing(github):
    github.start_from_a_later_commit()  # so that the depth-1 checkout leaves a commit out
    outputs = github.run_job("release-key-proof.yml", "build-bundle")
    build = github.tmp / "runners" / "build-bundle" / "workspace"
    assert github.git("rev-list", "--count", github.sha, cwd=build) == "1", "a shallow checkout"
    github.run_job("release-key-proof.yml", "proof", {"build-bundle": outputs})
    assert github.refs() == {"refs/heads/main": github.sha}
    assert "git-receive-pack" in github.log.read_text(encoding="utf-8")


def test_the_proof_fails_and_says_so_without_the_key(github):
    outputs = github.run_job("release-key-proof.yml", "build-bundle")
    github.key = ""
    with pytest.raises(StepFailed, match="the release-deploy environment gave no"):
        github.run_job("release-key-proof.yml", "proof", {"build-bundle": outputs})
