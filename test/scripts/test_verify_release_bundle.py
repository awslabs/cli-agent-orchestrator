"""``scripts/verify_release_bundle.py``: what the job with the release key refuses to push.

Every bundle here is real. One clone plays the job without the key and makes the bundle.
Another, a fresh clone at the base commit, plays the key job and checks it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, Dict, List, Tuple

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "verify_release_bundle.py"
FEATURE = ".devcontainer/features/cao/devcontainer-feature.json"
RELEASE_BOT = ("github-actions[bot]", "github-actions[bot]@users.noreply.github.com")
REPIN_BOT = ("github-actions[bot]", "41898282+github-actions[bot]@users.noreply.github.com")
MCP = "agent-plugin/cao/mcp.json"
FRAGMENT = "changelog.d/12.Fixed.md"


def _pyproject(version: str) -> str:
    return f'[project]\nname = "x"\nversion = "{version}"\n'


class Jobs:
    """The job without the key (``build``) and the key job's checkout (``key_job``)."""

    def __init__(self, tmp: Path) -> None:
        self.build, self.key_job = tmp / "build", tmp / "key_job"
        self.bundle, self.output = tmp / "release.bundle", tmp / "output"
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(tmp),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GITHUB_OUTPUT": str(self.output),
        }
        self.git("init", "-q", "-b", "main", str(self.build), cwd=tmp)
        for path, text in {
            "pyproject.toml": _pyproject("0.9.0"),
            "uv.lock": "1.0.0\n",
            "CHANGELOG.md": "# Changelog\n",
            FEATURE: "1.0.0\n",
            FRAGMENT: "- Fixed.\n",
            "changelog.d/README.md": "readme\n",
            "README.md": "readme\n",
            MCP: "0.9.0\n",
            ".claude-plugin/marketplace.json": "0.9.0\n",
        }.items():
            self.write(path, text)
        self.commit("chore: older")
        self.older = self.head()
        self.write("README.md", "newer\n")
        self.write("pyproject.toml", _pyproject("1.0.0"))
        self.commit("chore: base")
        self.base = self.head()
        self.git("clone", "-q", str(self.build), str(self.key_job), cwd=tmp)

    def git(self, *args: str, cwd: Path | None = None, stdin: str = "") -> str:
        return subprocess.run(
            ["git", *args],
            cwd=cwd or self.build,
            env=self.env,
            input=stdin,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def head(self) -> str:
        return self.git("rev-parse", "HEAD")

    def write(self, path: str, text: str) -> None:
        target = self.build / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def commit(self, message: str, who: Tuple[str, str] = RELEASE_BOT, *extra: str) -> None:
        self.git("add", "-A")
        identity = ("-c", f"user.name={who[0]}", "-c", f"user.email={who[1]}")
        self.git(*identity, "commit", "-q", "-m", message, *extra)

    def bump(self, version: str = "1.0.1") -> None:
        self.write("pyproject.toml", _pyproject(version))
        self.write("uv.lock", f"{version}\n")
        self.write("CHANGELOG.md", f"# Changelog\n\n## {version}\n")
        self.write(FEATURE, f"{version}\n")
        (self.build / FRAGMENT).unlink(missing_ok=True)

    def release(self, who: Tuple[str, str] = RELEASE_BOT) -> None:
        self.commit("chore: release v1.0.1", who)
        self.git("tag", "v1.0.1")

    def repin(self, message: str = "chore(agent-plugin): repin packages to v1.0.0") -> None:
        self.commit(message, REPIN_BOT)

    def pack(self, *refs: str) -> None:
        self.git("bundle", "create", str(self.bundle), f"{self.base}..HEAD", *refs)

    def check(self, *mode: str, base: str = "") -> "subprocess.CompletedProcess[str]":
        return subprocess.run(
            [sys.executable, str(SCRIPT), *mode, "--bundle", str(self.bundle)]
            + ["--base", base or self.base],
            cwd=self.key_job,
            env=self.env,
            capture_output=True,
            text=True,
        )

    def use_as_base(self) -> None:
        """Make the build job's HEAD the commit that both jobs start from."""
        self.base = self.head()
        self.git("pull", "-q", "--ff-only", str(self.build), "HEAD", cwd=self.key_job)

    def with_entry(self, path: str, mode: str, kind: str, sha: str) -> str:
        """HEAD's tree with this one raw entry set, which no git command that stages can do.

        ``git mktree`` writes the mode as given and keeps an empty tree.
        """
        entry = f"{mode} {kind} {sha}"
        for parent in [*(str(p) for p in Path(path).parents if str(p) != "."), ""]:
            name = Path(path).name
            listed = self.git("ls-tree", f"HEAD:{parent}").splitlines()
            kept = [line for line in listed if line.split("\t")[1] != name]
            tree = self.git("mktree", stdin="".join(f"{x}\n" for x in [*kept, f"{entry}\t{name}"]))
            path, entry = parent, f"040000 tree {tree}"
        return tree

    def move_head_to(self, tree: str, message: str, parent: str) -> None:
        name, email = RELEASE_BOT
        identity = ("-c", f"user.name={name}", "-c", f"user.email={email}")
        commit = self.git(*identity, "commit-tree", tree, "-p", parent, "-m", message)
        self.git("update-ref", "HEAD", commit)

    def key_job_state(self) -> Dict[str, str]:
        return {
            "head": self.git("rev-parse", "HEAD", cwd=self.key_job),
            "refs": self.git("for-each-ref", cwd=self.key_job),
            "status": self.git("status", "--porcelain", cwd=self.key_job),
        }


@pytest.fixture
def jobs(tmp_path: Path) -> Jobs:
    return Jobs(tmp_path)


RELEASE = ("release", "--version", "1.0.1", "--bump", "patch")
REPIN = ("repin",)


def _good_release(jobs: Jobs) -> None:
    jobs.bump()
    jobs.release()
    jobs.pack("refs/tags/v1.0.1")


def _good_repin(jobs: Jobs) -> None:
    jobs.write(MCP, "1.0.0\n")
    jobs.write(".claude-plugin/marketplace.json", "1.0.0\n")
    jobs.write("agent-plugin/cao/new.md", "new\n")
    jobs.repin()
    jobs.pack()


@pytest.mark.parametrize(("build", "mode"), [(_good_release, RELEASE), (_good_repin, REPIN)])
def test_a_good_bundle_passes_and_leaves_the_checkout_alone(jobs, build, mode):
    before = jobs.key_job_state()
    build(jobs)
    result = jobs.check(*mode)
    assert result.returncode == 0, result.stdout + result.stderr
    assert jobs.output.read_text(encoding="utf-8") == f"commit={jobs.head()}\n"
    assert jobs.git("cat-file", "-t", jobs.head(), cwd=jobs.key_job) == "commit"
    assert jobs.key_job_state() == before


# Each builds a bundle that is good but for one thing.


def _release_with(change: Callable[[Jobs], None]) -> Callable[[Jobs], None]:
    def build(jobs: Jobs) -> None:
        jobs.bump()
        change(jobs)
        jobs.release()
        jobs.pack("refs/tags/v1.0.1")

    return build


def _repin_with(change: Callable[[Jobs], None]) -> Callable[[Jobs], None]:
    def build(jobs: Jobs) -> None:
        jobs.write(MCP, "1.0.0\n")
        change(jobs)
        jobs.repin()
        jobs.pack()

    return build


def _write(path: str, text: str = "x\n") -> Callable[[Jobs], None]:
    return lambda jobs: jobs.write(path, text)


def _delete(path: str) -> Callable[[Jobs], None]:
    return lambda jobs: (jobs.build / path).unlink()


def _make_executable(path: str) -> Callable[[Jobs], None]:
    return lambda jobs: (jobs.build / path).chmod(0o755)


def _symlink(path: str) -> Callable[[Jobs], None]:
    def change(jobs: Jobs) -> None:
        (jobs.build / path).unlink(missing_ok=True)
        (jobs.build / path).symlink_to("README.md")

    return change


def _submodule(path: str) -> Callable[[Jobs], None]:
    """A repository inside the tree, which ``git add`` records as a gitlink."""

    def change(jobs: Jobs) -> None:
        (jobs.build / path).unlink(missing_ok=True)
        jobs.git("clone", "-q", str(jobs.key_job), str(jobs.build / path))

    return change


def _extra_commit(jobs: Jobs) -> None:
    jobs.bump()
    jobs.commit("chore: first")
    jobs.write("uv.lock", "again\n")
    jobs.release()
    jobs.pack("refs/tags/v1.0.1")


def _extra_commit_that_no_ref_names(jobs: Jobs) -> None:
    """Every ref is right, and the pack holds one more commit."""
    _good_release(jobs)
    good = jobs.head()
    header = jobs.bundle.read_bytes().split(b"\n\n", 1)[0]
    # The global config is hidden, so a committer must be named; --author names only the author.
    who = ("-c", "user.name=x", "-c", "user.email=x@example.invalid")
    jobs.git(*who, "commit", "-q", "--amend", "-m", "hidden", "--author", "x <x@example.invalid>")
    names = f"{good}\n{jobs.head()}\n^{jobs.base}\n"
    pack = subprocess.run(
        ["git", "pack-objects", "--revs", "--stdout", "-q"],
        cwd=jobs.build,
        env=jobs.env,
        input=names.encode(),
        capture_output=True,
        check=True,
    ).stdout
    jobs.bundle.write_bytes(header + b"\n\n" + pack)


def _recommit(jobs: Jobs, *parents: str) -> None:
    """The release commit again, with other parents."""
    jobs.bump()
    jobs.release()
    name, email = RELEASE_BOT
    named = [arg for parent in parents for arg in ("-p", parent)]
    commit = jobs.git(
        *("-c", f"user.name={name}", "-c", f"user.email={email}"),
        *("commit-tree", "HEAD^{tree}", *named, "-m", "chore: release v1.0.1"),
    )
    jobs.git("reset", "-q", "--hard", commit)
    jobs.git("tag", "-f", "v1.0.1")
    jobs.pack("refs/tags/v1.0.1")


def _release_with_empty_tree(path: str) -> Callable[[Jobs], None]:
    def build(jobs: Jobs) -> None:
        jobs.bump()
        jobs.release()
        tree = jobs.with_entry(path, "040000", "tree", jobs.git("mktree"))
        _release_tree(jobs, tree)

    return build


def _release_with_raw_mode(path: str, mode: str) -> Callable[[Jobs], None]:
    def build(jobs: Jobs) -> None:
        jobs.bump()
        jobs.release()
        blob = jobs.git("rev-parse", f"HEAD:{path}")
        _release_tree(jobs, jobs.with_entry(path, mode, "blob", blob))

    return build


def _release_tree(jobs: Jobs, tree: str) -> None:
    """A good release commit but for its tree, which ``git diff`` shows as a good one."""
    shown = jobs.git("diff-tree", "-r", "--raw", jobs.base, "HEAD")
    jobs.move_head_to(tree, "chore: release v1.0.1", jobs.base)
    assert jobs.git("diff-tree", "-r", "--raw", jobs.base, "HEAD") == shown
    jobs.git("tag", "-f", "v1.0.1")
    jobs.pack("refs/tags/v1.0.1")


def _claim_only_the_base(jobs: Jobs) -> None:
    """Rewrite what the bundle says it needs, so only the commit shows its real parents."""
    header, pack = jobs.bundle.read_bytes().split(b"\n\n", 1)
    signature, *lines = header.split(b"\n")
    refs = [line for line in lines if not line.startswith(b"-")]
    needs = f"-{jobs.base} chore: base".encode()
    jobs.bundle.write_bytes(b"\n".join([signature, needs, *refs]) + b"\n\n" + pack)


def _two_parents(jobs: Jobs) -> None:
    _recommit(jobs, jobs.base, jobs.older)
    _claim_only_the_base(jobs)


def _wrong_parent(jobs: Jobs) -> None:
    _recommit(jobs, jobs.older)
    _claim_only_the_base(jobs)


def _built_on_an_older_commit(jobs: Jobs) -> None:
    jobs.git("reset", "-q", "--hard", jobs.older)
    jobs.bump()
    jobs.release()
    jobs.git(
        *("bundle", "create", str(jobs.bundle), f"{jobs.older}..HEAD", "refs/tags/v1.0.1"),
    )


def _tag_on_another_commit(jobs: Jobs) -> None:
    jobs.bump()
    jobs.release()
    jobs.git("tag", "-f", "v1.0.1", jobs.base)
    jobs.pack()
    data = jobs.bundle.read_bytes()
    line = f"{jobs.head()} HEAD\n".encode()
    assert data.count(line) == 1
    jobs.bundle.write_bytes(data.replace(line, line + f"{jobs.base} refs/tags/v1.0.1\n".encode()))


def _annotated_tag(jobs: Jobs) -> None:
    jobs.bump()
    jobs.commit("chore: release v1.0.1")
    jobs.git("-c", "user.name=x", "-c", "user.email=x", "tag", "-a", "v1.0.1", "-m", "x")
    jobs.pack("refs/tags/v1.0.1")


def _missing_tag(jobs: Jobs) -> None:
    jobs.bump()
    jobs.release()
    jobs.pack()


def _extra_ref(jobs: Jobs) -> None:
    jobs.bump()
    jobs.release()
    jobs.git("branch", "other")
    jobs.pack("refs/tags/v1.0.1", "refs/heads/other")


def _tag_for_another_version(jobs: Jobs) -> None:
    jobs.bump("1.0.2")
    jobs.commit("chore: release v1.0.2")
    jobs.git("tag", "v1.0.2")
    jobs.pack("refs/tags/v1.0.2")


def _release_as(version: str, base: str = "") -> Callable[[Jobs], None]:
    """A bundle whose tag, message and pyproject all agree on ``version``."""

    def build(jobs: Jobs) -> None:
        start = jobs.older if base == "older" else jobs.base
        jobs.git("reset", "-q", "--hard", start)
        jobs.bump(version)
        jobs.commit(f"chore: release v{version}")
        jobs.git("tag", f"v{version}")
        jobs.git("bundle", "create", str(jobs.bundle), f"{start}..HEAD", f"refs/tags/v{version}")

    return build


def _pyproject_at_another_version(jobs: Jobs) -> None:
    jobs.bump("1.0.2")
    jobs.release()
    jobs.pack("refs/tags/v1.0.1")


def _wrong_author(jobs: Jobs) -> None:
    jobs.bump()
    jobs.release(who=("Someone", "someone@example.invalid"))
    jobs.pack("refs/tags/v1.0.1")


def _wrong_committer(jobs: Jobs) -> None:
    jobs.bump()
    author = "{} <{}>".format(*RELEASE_BOT)
    jobs.commit("chore: release v1.0.1", ("Someone", "someone@example.invalid"), "--author", author)
    jobs.git("tag", "v1.0.1")
    jobs.pack("refs/tags/v1.0.1")


def _another_message(jobs: Jobs) -> None:
    jobs.bump()
    jobs.commit("chore: release v1.0.1\n\n[skip ci]")
    jobs.git("tag", "v1.0.1")
    jobs.pack("refs/tags/v1.0.1")


def _nothing_changed(jobs: Jobs) -> None:
    jobs.commit("chore: release v1.0.1", RELEASE_BOT, "--allow-empty")
    jobs.git("tag", "v1.0.1")
    jobs.pack("refs/tags/v1.0.1")


def _damaged_header(jobs: Jobs) -> None:
    _good_release(jobs)
    jobs.bundle.write_bytes(b"not a bundle" + jobs.bundle.read_bytes())


def _damaged_pack(jobs: Jobs) -> None:
    _good_release(jobs)
    data = bytearray(jobs.bundle.read_bytes())
    data[-30] ^= 0xFF
    jobs.bundle.write_bytes(bytes(data))


def _cut_short(jobs: Jobs) -> None:
    _good_release(jobs)
    jobs.bundle.write_bytes(jobs.bundle.read_bytes()[:-40])


HIDDEN = "holds something that git diff does not show"


def _pack_name(jobs: Jobs) -> bytes:
    """What ``index-pack`` calls the pack of this bundle, found in a clone of the key job."""
    clone = jobs.build.parent / "clone"
    jobs.git("clone", "-q", str(jobs.key_job), str(clone))
    pack = jobs.bundle.read_bytes().split(b"\n\n", 1)[1]
    command = ["git", "index-pack", "--stdin", "--fix-thin"]
    added = subprocess.run(
        command, cwd=clone, env=jobs.env, input=pack, capture_output=True, check=True
    )
    return added.stdout.split()[1]


def _good_release_and(tail: Callable[[Jobs], bytes]) -> Callable[[Jobs], None]:
    """``index-pack`` copies what follows the pack to its own output, after the pack's name."""

    def build(jobs: Jobs) -> None:
        _good_release(jobs)
        jobs.bundle.write_bytes(jobs.bundle.read_bytes() + tail(jobs))

    return build


TAIL = "something follows the pack in the bundle"

REFUSALS: Dict[str, Tuple[Callable[[Jobs], None], Tuple[str, ...], str]] = {
    "extra-commit": (_extra_commit, RELEASE, "carries 2 new commits"),
    "hidden-extra-commit": (_extra_commit_that_no_ref_names, RELEASE, "carries 2 new commits"),
    "two-parents": (_two_parents, RELEASE, "has 2 parents, not one"),
    "wrong-parent": (_wrong_parent, RELEASE, "not the base"),
    "older-base": (_built_on_an_older_commit, RELEASE, "not on the base"),
    "file-outside-the-set": (
        _release_with(_write("scripts/with_deploy_key.sh")),
        RELEASE,
        "adds 'scripts/with_deploy_key.sh', which it may not",
    ),
    "edit-outside-the-set": (
        _release_with(_write("README.md")),
        RELEASE,
        "changes 'README.md', which it may not",
    ),
    "new-fragment": (
        _release_with(_write("changelog.d/13.Fixed.md")),
        RELEASE,
        "adds 'changelog.d/13.Fixed.md', which it may not",
    ),
    "other-deletion": (
        _release_with(_delete("changelog.d/README.md")),
        RELEASE,
        "deletes 'changelog.d/README.md', which it may not",
    ),
    "release-file-deleted": (
        _release_with(_delete("uv.lock")),
        RELEASE,
        "deletes 'uv.lock', which it may not",
    ),
    "mode-change": (
        _release_with(_make_executable("uv.lock")),
        RELEASE,
        "the mode of 'uv.lock' changes from 100644 to 100755",
    ),
    "symlink": (_release_with(_symlink("CHANGELOG.md")), RELEASE, "'CHANGELOG.md' is a symlink"),
    "submodule": (_release_with(_submodule("uv.lock")), RELEASE, "'uv.lock' is a submodule"),
    "empty-directory": (_release_with_empty_tree("x-evil"), RELEASE, HIDDEN),
    "nested-empty-directory": (
        _release_with_empty_tree(".devcontainer/features/x"),
        RELEASE,
        HIDDEN,
    ),
    "raw-mode-outside-the-set": (_release_with_raw_mode("README.md", "100664"), RELEASE, HIDDEN),
    "raw-mode-in-the-set": (_release_with_raw_mode("uv.lock", "100600"), RELEASE, HIDDEN),
    "tag-on-another-commit": (_tag_on_another_commit, RELEASE, "refs/tags/v1.0.1 is at"),
    "annotated-tag": (_annotated_tag, RELEASE, "refs/tags/v1.0.1 is at"),
    "missing-tag": (_missing_tag, RELEASE, "holds the refs ['HEAD'], not exactly"),
    "extra-ref": (_extra_ref, RELEASE, "'refs/heads/other', 'refs/tags/v1.0.1'], not exactly"),
    "tag-is-not-job-1s-version": (_tag_for_another_version, RELEASE, "refs/tags/v1.0.2'], not"),
    "pyproject-is-not-the-tags-version": (
        _pyproject_at_another_version,
        RELEASE,
        "pyproject.toml says '1.0.2'",
    ),
    "job-1s-version-is-malformed": (
        _good_release,
        ("release", "--version", "1.0.1; true", "--bump", "patch"),
        "is 1.0.1, not '1.0.1; true'",
    ),
    "minor-when-the-preflight-said-patch": (
        _release_as("1.1.0"),
        ("release", "--version", "1.1.0", "--bump", "patch"),
        "is 1.0.1, not '1.1.0'",
    ),
    "minor-bundle-with-the-right-version-claimed": (
        _release_as("1.1.0"),
        RELEASE,
        "refs/tags/v1.1.0'], not exactly",
    ),
    "right-bump-from-another-base": (
        _release_as("0.9.1", base="older"),
        ("release", "--version", "0.9.1", "--bump", "patch"),
        "is 1.0.1, not '0.9.1'",
    ),
    "no-bump": (_good_release, (*RELEASE[:-1], ""), "the bump is '', not one of"),
    "unknown-bump": (_good_release, (*RELEASE[:-1], "Patch"), "the bump is 'Patch', not one of"),
    "wrong-author": (_wrong_author, RELEASE, "the author of commit"),
    "wrong-committer": (_wrong_committer, RELEASE, "the committer of commit"),
    "wrong-message": (_another_message, RELEASE, "the message of commit"),
    "no-change": (_nothing_changed, RELEASE, "the commit changes nothing"),
    "damaged-header": (_damaged_header, RELEASE, "the bundle is not valid here"),
    "damaged-pack": (_damaged_pack, RELEASE, "the bundle's objects are damaged"),
    "cut-short": (_cut_short, RELEASE, "the bundle's objects are damaged"),
    "word-after-the-pack": (_good_release_and(lambda jobs: b"JUNK"), RELEASE, TAIL),
    "workflow-command-after-the-pack": (
        _good_release_and(lambda jobs: b"\n::warning::x\n\xff\xfe"),
        RELEASE,
        TAIL,
    ),
    "pack-name-after-the-pack": (
        _good_release_and(lambda jobs: b" " + _pack_name(jobs)),
        RELEASE,
        TAIL,
    ),
    "missing-file": (lambda jobs: None, RELEASE, "the bundle is not valid here"),
    "repin-with-a-tag": (_good_release, REPIN, "not exactly ['HEAD']"),
    "repin-release-file": (
        _repin_with(_write("pyproject.toml", _pyproject("9.9.9"))),
        REPIN,
        "changes 'pyproject.toml', which it may not",
    ),
    "repin-near-miss-path": (
        _repin_with(_write("agent-pluginX/mcp.json")),
        REPIN,
        "adds 'agent-pluginX/mcp.json', which it may not",
    ),
    "repin-mode-change": (_repin_with(_make_executable(MCP)), REPIN, "the mode of"),
    "repin-symlink": (_repin_with(_symlink("agent-plugin/link")), REPIN, "is a symlink"),
    "repin-submodule": (_repin_with(_submodule("agent-plugin/sub")), REPIN, "is a submodule"),
    "repin-other-version": (
        lambda jobs: (
            jobs.write(MCP, "x\n"),
            jobs.repin("chore(agent-plugin): repin packages to v9.9.9"),
            jobs.pack(),
        ),
        REPIN,
        "the message of commit",
    ),
}


@pytest.mark.parametrize("name", REFUSALS)
def test_a_bad_bundle_is_refused_with_the_reason(jobs, name):
    build, mode, reason = REFUSALS[name]
    before = jobs.key_job_state()
    build(jobs)
    result = jobs.check(*mode)
    assert result.returncode == 1, result.stdout + result.stderr
    assert reason in result.stdout
    assert result.stdout.startswith("::error::refusing to push: ")
    assert result.stdout.count("\n") == 1, "the reason stays on one line"
    assert result.stderr == ""
    assert not jobs.output.exists()
    assert jobs.key_job_state() == before


@pytest.mark.parametrize(
    ("part", "version"), [("patch", "1.0.1"), ("minor", "1.1.0"), ("major", "2.0.0")]
)
def test_the_version_the_preflight_asked_for_passes(jobs, part, version):
    _release_as(version)(jobs)
    result = jobs.check("release", "--version", version, "--bump", part)
    assert result.returncode == 0, result.stdout + result.stderr


def test_a_fragment_that_is_a_symlink_in_the_base_may_not_be_deleted(jobs):
    """bump_version.py refuses one, so a real release never deletes it."""
    link = "changelog.d/13.Fixed.md"
    (jobs.build / link).symlink_to("README.md")
    jobs.commit("chore: add a link")
    jobs.use_as_base()
    _release_with(_delete(link))(jobs)
    result = jobs.check(*RELEASE)
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"deletes '{link}', which it may not" in result.stdout


def test_a_repin_may_delete_a_regular_file(jobs):
    _repin_with(_delete(".claude-plugin/marketplace.json"))(jobs)
    result = jobs.check(*REPIN)
    assert result.returncode == 0, result.stdout + result.stderr
    deleted = jobs.git("diff", "--name-only", "--diff-filter=D", jobs.base, "HEAD")
    assert deleted == ".claude-plugin/marketplace.json"


@pytest.mark.parametrize(("make", "mode"), [(_symlink, "120000"), (_submodule, "160000")])
def test_a_repin_may_not_delete_a_symlink_or_a_submodule(jobs, make, mode):
    path = "agent-plugin/odd"
    make(path)(jobs)
    jobs.commit("chore: add an entry that is not a regular file")
    assert jobs.git("ls-tree", "HEAD", path).startswith(f"{mode} ")
    jobs.use_as_base()
    jobs.write(MCP, "1.0.0\n")
    odd = jobs.build / path
    odd.unlink() if odd.is_symlink() else shutil.rmtree(odd)
    jobs.repin()
    jobs.pack()
    before = jobs.key_job_state()
    result = jobs.check(*REPIN)
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"deletes '{path}', which it may not" in result.stdout
    assert not jobs.output.exists()
    assert jobs.key_job_state() == before


def test_a_base_that_git_would_not_write_is_refused(jobs):
    """Else a release could change the raw mode back, and no diff would show that either."""
    blob = jobs.git("rev-parse", "HEAD:README.md")
    tree = jobs.with_entry("README.md", "100664", "blob", blob)
    jobs.move_head_to(tree, "chore: raw mode", jobs.base)
    jobs.use_as_base()
    jobs.bump()
    jobs.release()
    fixed = jobs.with_entry("README.md", "100644", "blob", blob)
    _release_tree(jobs, fixed)
    result = jobs.check(*RELEASE)
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"the tree of commit {jobs.base} {HIDDEN}" in result.stdout


def test_a_base_that_is_not_the_checkout_is_refused(jobs):
    _good_release(jobs)
    result = jobs.check(*RELEASE, base=jobs.older)
    assert result.returncode == 1
    assert "is checked out" in result.stdout


def test_text_from_the_bundle_cannot_start_a_workflow_command(jobs):
    _release_with(_write("a\n::warning::x"))(jobs)
    result = jobs.check(*RELEASE)
    assert result.returncode == 1
    lines: List[str] = result.stdout.splitlines()
    assert [line for line in lines if line.startswith("::")] == lines[:1]
