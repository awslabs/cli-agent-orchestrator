"""Exercise GitHub risk-label I/O without making network requests."""

import importlib.util
import json
import subprocess
from pathlib import Path
from urllib.parse import unquote

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/risk_label_github.py"
SHA = "a" * 40
REPO = "awslabs/cli-agent-orchestrator"


@pytest.fixture
def module():
    spec = importlib.util.spec_from_file_location("risk_label_github", SCRIPT)
    assert spec and spec.loader
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


@pytest.fixture
def fake(monkeypatch):
    calls = []
    replies = {}

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if cmd[0] == "gh":
            method = cmd[cmd.index("--method") + 1]
            path = next(value for value in cmd if value.startswith(("repos/", "rate_limit")))
            answer = replies.get(
                (method, path),
                {"resources": {"core": {"remaining": 10000}}} if path == "rate_limit" else [],
            )
            if isinstance(answer, Exception):
                return subprocess.CompletedProcess(cmd, 1, "", "API failed")
            return subprocess.CompletedProcess(cmd, 0, json.dumps(answer), "")
        answer = (
            replies.get(("CODEOWNERS", cmd[-1]), (0, ""))
            if cmd[1] == "-c"
            else replies.get(("SCRIPT", cmd[-1]), (0, '{"label":"risk: low","rules":[]}\nignored'))
        )
        if answer == "AUTO":
            label = "risk: high" if ".github/workflows/ci.yml" in kwargs["input"] else "risk: low"
            answer = (0, json.dumps({"label": label, "rules": []}))
        return subprocess.CompletedProcess(cmd, answer[0], answer[1], "")

    monkeypatch.setattr(subprocess, "run", run)
    return replies, calls


def pr(number=12, labels=None, head=SHA, state="open", changed_files=1):
    return {
        "number": number,
        "head": {"sha": head},
        "state": state,
        "changed_files": changed_files,
        "base": {"sha": "b" * 40, "ref": "main"},
        "labels": [{"name": name} for name in (labels or [])],
    }


def files(count=1):
    return [
        {"filename": f"docs/page-{index}.md", "additions": 1, "deletions": 0}
        for index in range(count)
    ]


def comparison():
    return f"repos/{REPO}/compare/{'b' * 40}...{SHA}"


@pytest.mark.parametrize("count,expected", [(3000, "truncated"), (0, "empty")])
def test_fail_closed_file_count(module, fake, count, expected, tmp_path, monkeypatch):
    replies, calls = fake
    replies[("GET", comparison())] = {"files": files(300 if count else 0)}
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    replies[("GET", f"repos/{REPO}/pulls/12")] = pr(changed_files=count)
    assert module.main(["classify", "--repo", REPO, "--pr", "12", "--script", "test.py"]) == 0
    result = json.loads((tmp_path / "out").read_text().split("=", 1)[1])[0]
    assert (result["state"], result["reason"]) == ("refused", expected)
    assert all(cmd[0] != "python3" or cmd[1] == "-c" for cmd, _ in calls)
    assert sum("/compare/" in str(cmd) for cmd, _ in calls) == 1


def test_compare_boundary(module, fake):
    replies, calls = fake
    for count, state in ((299, "ok"), (300, "refused")):
        replies[("GET", comparison())] = {"files": files(count)}
        calls.clear()
        entry = module.classify_one(REPO, pr(changed_files=count), Path("test.py"))
        assert entry["state"] == state
        if state == "refused":
            assert entry["reason"] == "truncated"
        assert sum(cmd[0] == "python3" for cmd, _ in calls) == (count == 299)


def test_bad_base_sha_refused_before_compare(module, fake):
    pull = pr()
    pull["base"]["sha"] = "not-a-sha"
    entry = module.classify_one(REPO, pull, Path("test.py"))
    assert entry["state"] == "error"
    assert not any("/compare/" in str(cmd) for cmd, _ in fake[1])


def test_budget_degrades_to_stripping(module, fake, tmp_path, monkeypatch):
    replies, calls = fake
    listing = [pr(12, ["risk: low"]), pr(13, ["risk: high"])]
    replies[("GET", f"repos/{REPO}/pulls?state=open&per_page=100&page=1")] = listing
    replies[("GET", comparison())] = {"files": files()}
    replies[("SCRIPT", "test.py")] = (0, '{"label":"risk: high","rules":[]}')
    replies[("GET", "rate_limit")] = {"resources": {"core": {"remaining": 18}}}
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    assert module.main(["classify", "--repo", REPO, "--pr", "", "--script", "test.py"]) == 0
    entries = json.loads((tmp_path / "out").read_text().split("=", 1)[1])
    assert [entry["state"] for entry in entries] == ["ok", "refused"]
    assert entries[1]["reason"] == "budget"
    assert sum("rate_limit" in str(cmd) for cmd, _ in calls) == 1
    assert not any("/pulls/13" in str(cmd) for cmd, _ in calls)
    replies[("GET", "rate_limit")] = {"resources": {"core": {"remaining": 14}}}
    replies[("GET", f"repos/{REPO}/labels?per_page=100&page=1")] = [
        {"name": label} for label in module.RISK_LABELS
    ]
    replies[("GET", f"repos/{REPO}/pulls/12")] = listing[0]
    replies[("GET", f"repos/{REPO}/pulls/13")] = listing[1]
    monkeypatch.setenv("LABELS", json.dumps(entries))
    assert module.main(["apply", "--repo", REPO]) == 1
    assert [
        (cmd[cmd.index("--method") + 1], next(v for v in cmd if v.startswith("repos/")))
        for cmd, _ in calls
        if "DELETE" in cmd
    ] == [
        ("DELETE", f"repos/{REPO}/issues/12/labels/risk%3A%20low"),
        ("DELETE", f"repos/{REPO}/issues/13/labels/risk%3A%20high"),
    ]


def test_shared_budget_classify_then_apply_never_leaves_stale_labels(module, tmp_path, monkeypatch):
    class BudgetHub:
        def __init__(self):
            self.remaining = 1000
            self.sequence = 0
            self.pulls = {
                number: {"head": self.next_head(), "high": False, "labels": {"risk: low"}}
                for number in range(1, 251)
            }
            self.calls_at_zero = 0
            self.deletes = 0

        def next_head(self):
            self.sequence += 1
            return f"{self.sequence:040x}"

        def pull(self, number):
            item = self.pulls[number]
            return {
                "number": number,
                "state": "open",
                "head": {"sha": item["head"]},
                "base": {"sha": "b" * 40, "ref": "main"},
                "changed_files": 1,
                "labels": [{"name": name} for name in sorted(item["labels"])],
            }

        def run(self, command, **kwargs):
            if command[0] != "gh":
                if command[1] == "-c":
                    return subprocess.CompletedProcess(command, 0, "", "")
                label = (
                    "risk: high" if ".github/workflows/x.yml" in kwargs["input"] else "risk: low"
                )
                return subprocess.CompletedProcess(
                    command, 0, json.dumps({"label": label, "rules": []}), ""
                )
            path = next(value for value in command if value.startswith(("repos/", "rate_limit")))
            method = command[command.index("--method") + 1]
            if self.remaining <= 0:
                self.calls_at_zero += 1
                return subprocess.CompletedProcess(command, 1, "", "rate limited")
            if path == "rate_limit":
                result = {"resources": {"core": {"remaining": self.remaining}}}
            else:
                self.remaining -= 1
                rest = path.removeprefix(f"repos/{REPO}/")
                if rest.startswith("pulls?state=open"):
                    page = int(rest.rsplit("=", 1)[1])
                    numbers = range((page - 1) * 100 + 1, min(page * 100, 250) + 1)
                    result = [self.pull(number) for number in numbers]
                elif rest.startswith("pulls/"):
                    result = self.pull(int(rest.split("/")[1]))
                elif rest.startswith("compare/"):
                    head = rest.split("...")[1]
                    item = next(item for item in self.pulls.values() if item["head"] == head)
                    filename = ".github/workflows/x.yml" if item["high"] else "docs/x.md"
                    result = {"files": [{"filename": filename, "additions": 1, "deletions": 0}]}
                elif rest.startswith("labels?"):
                    result = [{"name": name} for name in module.RISK_LABELS]
                else:
                    number = int(rest.split("/")[1])
                    if method == "POST":
                        self.pulls[number]["labels"].update(json.loads(kwargs["input"])["labels"])
                    elif method == "DELETE":
                        self.pulls[number]["labels"].discard(unquote(rest.split("/labels/")[1]))
                        self.deletes += 1
                    else:
                        raise AssertionError(command)
                    result = []
            return subprocess.CompletedProcess(command, 0, json.dumps(result), "")

    hub = BudgetHub()
    monkeypatch.setattr(subprocess, "run", hub.run)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    for tick in range(4):
        for number in range(tick * 5 + 1, tick * 5 + 6):
            hub.pulls[number]["head"] = hub.next_head()
            hub.pulls[number]["high"] = True
        (tmp_path / "out").write_text("")
        assert module.main(["classify", "--repo", REPO, "--pr", "", "--script", "fake.py"]) == 0
        entries = json.loads((tmp_path / "out").read_text().split("=", 1)[1])
        assert any(entry.get("reason") == "budget" for entry in entries)
        required = 6 + sum(
            4 if entry["state"] == "ok" else 2
            for entry in entries
            if entry.get("had_risk", True) or entry["state"] == "ok"
        )
        assert hub.remaining >= required
        monkeypatch.setenv("LABELS", json.dumps(entries))
        deletes_before = hub.deletes
        assert module.main(["apply", "--repo", REPO]) == 1
        assert hub.deletes > deletes_before
        assert hub.calls_at_zero == 0
        for item in hub.pulls.values():
            labels = item["labels"] & set(module.RISK_LABELS)
            assert not labels or labels == {"risk: high" if item["high"] else "risk: low"}


def test_budget_below_reserve_stops_before_output(module, fake, tmp_path, monkeypatch):
    fake[0][("GET", "rate_limit")] = {"resources": {"core": {"remaining": 1}}}
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    assert module.main(["classify", "--repo", REPO, "--pr", "", "--script", "test.py"]) == 1
    assert not (tmp_path / "out").exists()
    assert all(cmd[0] != "gh" or "rate_limit" in str(cmd) for cmd, _ in fake[1])


def test_apply_changed_base_and_file_count_strip(module, fake, monkeypatch):
    replies, calls = fake
    replies[("GET", f"repos/{REPO}/labels?per_page=100&page=1")] = [
        {"name": label} for label in module.RISK_LABELS
    ]
    changed = pr(12, ["risk: low"])
    changed["base"]["ref"] = "other"
    replies[("GET", f"repos/{REPO}/pulls/12")] = changed
    mismatched = pr(13, ["risk: low"], changed_files=2)
    mismatched["base"]["ref"] = "main"
    replies[("GET", f"repos/{REPO}/pulls/13")] = mismatched
    monkeypatch.setenv(
        "LABELS",
        json.dumps(
            [
                {
                    "pr": 12,
                    "head": SHA,
                    "base": "main",
                    "files_count": 1,
                    "label": "risk: high",
                    "rules": [],
                    "state": "ok",
                },
                {
                    "pr": 13,
                    "head": SHA,
                    "base": "main",
                    "files_count": 1,
                    "label": "risk: low",
                    "rules": [],
                    "state": "ok",
                },
            ]
        ),
    )
    assert module.main(["apply", "--repo", REPO]) == 1
    assert not any("POST" in cmd for cmd, _ in calls)
    assert [
        next(value for value in cmd if value.startswith("repos/"))
        for cmd, _ in calls
        if "DELETE" in cmd
    ] == [f"repos/{REPO}/issues/13/labels/risk%3A%20low"]


def test_rejected_invalid_and_isolated_errors(module, fake, tmp_path, monkeypatch):
    replies, calls = fake
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    replies[("GET", f"repos/{REPO}/pulls?state=open&per_page=100&page=1")] = [pr(12), pr(13)]
    replies[("GET", comparison())] = {
        "files": [{"filename": "<b>x</b>\n@user", "additions": 1, "deletions": 0}]
    }
    replies[("GET", f"repos/{REPO}/compare/{'b' * 40}...{'c' * 40}")] = RuntimeError()
    replies[("GET", f"repos/{REPO}/pulls?state=open&per_page=100&page=1")][0]["head"]["sha"] = (
        "c" * 40
    )
    assert module.main(["classify", "--repo", REPO, "--pr", "", "--script", "test.py"]) == 0
    results = json.loads((tmp_path / "out").read_text().split("=", 1)[1])
    assert [entry["state"] for entry in results] == ["error", "ok"]
    assert "<b>x</b>" not in (tmp_path / "summary").read_text()
    assert "<b>x</b>" not in (tmp_path / "out").read_text()
    script_calls = [kwargs for cmd, kwargs in calls if cmd[0] != "gh"]
    assert script_calls and all(kwargs["env"].keys() == {"PATH"} for kwargs in script_calls)
    assert "test.py" in calls[-1][0]
    replies[("GET", f"repos/{REPO}/pulls?state=open&per_page=100&page=1")] = RuntimeError()
    assert module.main(["classify", "--repo", REPO, "--pr", "", "--script", "test.py"]) != 0


@pytest.mark.parametrize(
    "answer,state,reason",
    [
        ((2, ""), "refused", "rejected"),
        ((0, '{"label":"risk: unknown","rules":[]}'), "error", "invalid_output"),
        ((0, '{"label":"risk: low","rules":["bad-rule"]}'), "error", "invalid_output"),
    ],
)
def test_classifier_rejections(module, fake, tmp_path, monkeypatch, answer, state, reason):
    replies, _ = fake
    replies[("GET", f"repos/{REPO}/pulls/12")] = pr()
    replies[("GET", comparison())] = {"files": files()}
    replies[("SCRIPT", "test.py")] = answer
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    assert module.main(["classify", "--repo", REPO, "--pr", "12", "--script", "test.py"]) == 0
    result = json.loads((tmp_path / "out").read_text().split("=", 1)[1])[0]
    assert result["state"] == state
    assert result.get("reason") == reason


def test_unsupported_main_codeowners_is_run_wide_failure(
    module, fake, tmp_path, monkeypatch, capsys
):
    script_dir = tmp_path / "scripts"
    script_dir.mkdir()
    owners = tmp_path / ".github"
    owners.mkdir()
    (script_dir / "risk_label.py").write_text((ROOT / "scripts/risk_label.py").read_text())
    (owners / "CODEOWNERS").write_text("*.py @owners\n")
    fake[0][("CODEOWNERS", str(script_dir / "risk_label.py"))] = (1, "")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    assert (
        module.main(
            ["classify", "--repo", REPO, "--pr", "", "--script", str(script_dir / "risk_label.py")]
        )
        == 1
    )
    assert not (tmp_path / "out").exists()
    assert "CODEOWNERS cannot be parsed" in capsys.readouterr().err
    assert not any(cmd[0] == "gh" for cmd, _ in fake[1])


def test_closed_dispatch_fails_before_compare(module, fake, tmp_path, monkeypatch, capsys):
    fake[0][("GET", f"repos/{REPO}/pulls/12")] = pr(state="closed")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    assert module.main(["classify", "--repo", REPO, "--pr", "12", "--script", "test.py"]) == 1
    assert "Requested PR is not open" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()
    assert not any("/compare/" in str(cmd) for cmd, _ in fake[1])


def test_invalid_base_does_not_block_other_pr_labels(module, fake, tmp_path, monkeypatch):
    invalid = pr(labels=["risk: low"])
    invalid["base"]["ref"] = "feat+x"
    normal = pr(number=13, head="c" * 40)
    fake[0][("GET", f"repos/{REPO}/pulls?state=open&per_page=100&page=1")] = [
        invalid,
        normal,
    ]
    fake[0][("GET", f"repos/{REPO}/compare/{'b' * 40}...{'c' * 40}")] = {"files": files()}
    fake[0][("GET", f"repos/{REPO}/pulls/12")] = invalid
    fake[0][("GET", f"repos/{REPO}/pulls/13")] = normal
    fake[0][("GET", f"repos/{REPO}/labels?per_page=100&page=1")] = [
        {"name": label} for label in module.RISK_LABELS
    ]
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))

    assert module.main(["classify", "--repo", REPO, "--pr", "", "--script", "test.py"]) == 0
    entries = json.loads((tmp_path / "out").read_text().split("=", 1)[1])
    assert entries[0]["state"] == "error"
    assert "base" not in entries[0]
    assert entries[1]["state"] == "ok"
    monkeypatch.setenv("LABELS", json.dumps(entries))
    assert module.main(["apply", "--repo", REPO]) == 1
    writes = [(cmd, kwargs) for cmd, kwargs in fake[1] if "POST" in cmd or "DELETE" in cmd]
    assert any("issues/12/labels/risk%3A%20low" in str(cmd) for cmd, _ in writes)
    assert any("issues/13/labels" in str(cmd) and "POST" in cmd for cmd, _ in writes)


def test_open_pr_pagination_limit_fails_before_output(module, fake, tmp_path, monkeypatch, capsys):
    for page in range(1, 101):
        fake[0][("GET", f"repos/{REPO}/pulls?state=open&per_page=100&page={page}")] = [pr()] * 100
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    assert module.main(["classify", "--repo", REPO, "--pr", "", "--script", "test.py"]) == 1
    assert "Open PR list exceeded pagination limit" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()
    assert len([cmd for cmd, _ in fake[1] if "pulls?state=open" in str(cmd)]) == 100


def test_large_pr_uses_compare_cap(module, fake, tmp_path, monkeypatch):
    fake[0][("GET", f"repos/{REPO}/pulls/12")] = pr(changed_files=3000)
    fake[0][("GET", comparison())] = {"files": files(300)}
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    assert module.main(["classify", "--repo", REPO, "--pr", "12", "--script", "test.py"]) == 0
    assert json.loads((tmp_path / "out").read_text().split("=", 1)[1])[0]["reason"] == "truncated"
    assert not any("/files" in str(cmd) for cmd, _ in fake[1])


def test_rate_limit_precheck_stops_without_writes(module, fake, monkeypatch, capsys):
    fake[0][("GET", "rate_limit")] = {"resources": {"core": {"remaining": 1}}}
    fake[0][("GET", f"repos/{REPO}/labels?per_page=100&page=1")] = [
        {"name": label} for label in module.RISK_LABELS
    ]
    fake[0][("GET", f"repos/{REPO}/pulls/12")] = pr()
    monkeypatch.setenv(
        "LABELS",
        json.dumps([{"pr": 12, "head": SHA, "label": "risk: low", "rules": [], "state": "ok"}]),
    )
    assert module.main(["apply", "--repo", REPO]) == 1
    assert "rate limit" in capsys.readouterr().err.lower()
    assert not any("POST" in cmd or "DELETE" in cmd for cmd, _ in fake[1])


def test_apply_failure_logs_only_exception_class(module, fake, monkeypatch, capsys):
    fake[0][("GET", f"repos/{REPO}/labels?per_page=100&page=1")] = [
        {"name": label} for label in module.RISK_LABELS
    ]
    fake[0][("GET", f"repos/{REPO}/pulls/12")] = RuntimeError("untrusted text")
    monkeypatch.setenv(
        "LABELS",
        json.dumps([{"pr": 12, "head": SHA, "label": "risk: low", "rules": [], "state": "ok"}]),
    )
    assert module.main(["apply", "--repo", REPO]) == 1
    assert "Risk labeling failed for #12: ValueError" in capsys.readouterr().err
    assert not any("POST" in cmd or "DELETE" in cmd for cmd, _ in fake[1])


def test_list_without_changed_files_uses_compare(module, fake, tmp_path, monkeypatch):
    listing = pr()
    listing.pop("changed_files")
    fake[0][("GET", f"repos/{REPO}/pulls?state=open&per_page=100&page=1")] = [listing]
    fake[0][("GET", comparison())] = {"files": files(300)}
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    assert module.main(["classify", "--repo", REPO, "--pr", "", "--script", "test.py"]) == 0
    assert json.loads((tmp_path / "out").read_text().split("=", 1)[1])[0]["reason"] == "truncated"
    assert any("/compare/" in str(cmd) for cmd, _ in fake[1])
    assert not any(f"/pulls/12" in str(cmd) for cmd, _ in fake[1])


def test_aba_files_are_pinned_to_head(module, fake, tmp_path, monkeypatch):
    fake[0][("GET", f"repos/{REPO}/pulls/12")] = pr()
    fake[0][("GET", f"repos/{REPO}/compare/{'b' * 40}...{SHA}")] = {
        "files": [{"filename": ".github/workflows/ci.yml", "additions": 1, "deletions": 0}]
    }
    fake[0][("GET", f"repos/{REPO}/pulls/12/files?per_page=100&page=1")] = files()
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    fake[0][("SCRIPT", "test.py")] = "AUTO"
    assert module.main(["classify", "--repo", REPO, "--pr", "12", "--script", "test.py"]) == 0
    entry = json.loads((tmp_path / "out").read_text().split("=", 1)[1])[0]
    assert entry["label"] == "risk: high"
    assert any("/compare/" in str(cmd) for cmd, _ in fake[1])
    assert not any("/pulls/12/files" in str(cmd) for cmd, _ in fake[1])
    fake[0][("GET", f"repos/{REPO}/labels?per_page=100&page=1")] = [
        {"name": label} for label in module.RISK_LABELS
    ]
    monkeypatch.setenv("LABELS", json.dumps([entry]))
    assert module.main(["apply", "--repo", REPO]) == 0
    writes = [(cmd, kwargs) for cmd, kwargs in fake[1] if "POST" in cmd or "DELETE" in cmd]
    assert len(writes) == 1
    assert json.loads(writes[0][1]["input"]) == {"labels": ["risk: high"]}


def test_rename_away_from_an_owned_path_stays_high(module, fake, tmp_path, monkeypatch):
    fake[0][("GET", f"repos/{REPO}/pulls/12")] = pr()
    renamed = {
        "filename": "docs/ci.yml",
        "previous_filename": ".github/workflows/ci.yml",
        "additions": 0,
        "deletions": 0,
    }
    fake[0][("GET", f"repos/{REPO}/compare/{'b' * 40}...{SHA}")] = {"files": [renamed]}
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    fake[0][("SCRIPT", "test.py")] = "AUTO"
    assert module.main(["classify", "--repo", REPO, "--pr", "12", "--script", "test.py"]) == 0
    entry = json.loads((tmp_path / "out").read_text().split("=", 1)[1])[0]
    assert entry["label"] == "risk: high"


@pytest.mark.parametrize(
    "value,accepted",
    [("", True), ("12", True), ("012", False), ("-1", False), ("1;id", False), ("1 2", False)],
)
def test_pr_input(module, value, accepted):
    assert module.valid_pr_input(value) is accepted


def test_apply_replace_refused_and_error(module, fake, monkeypatch):
    replies, calls = fake
    replies[("GET", f"repos/{REPO}/labels?per_page=100&page=1")] = [
        {"name": label} for label in module.RISK_LABELS
    ]
    for number, labels in [
        (12, ["risk: medium", "dependencies"]),
        (13, ["risk: low", "risk: medium"]),
        (14, ["risk: high"]),
        (15, ["risk: low"]),
    ]:
        replies[("GET", f"repos/{REPO}/pulls/{number}")] = pr(number, labels)
    entries = [
        {"pr": 12, "head": SHA, "label": "risk: high", "rules": [], "state": "ok"},
        {"pr": 13, "head": SHA, "label": "risk: low", "rules": [], "state": "ok"},
        {"pr": 14, "head": SHA, "label": None, "rules": [], "state": "refused", "reason": "empty"},
        {"pr": 15, "head": SHA, "label": None, "rules": [], "state": "error"},
    ]
    monkeypatch.setenv("LABELS", json.dumps(entries))
    assert module.main(["apply", "--repo", REPO]) == 1
    writes = [
        (cmd[cmd.index("--method") + 1], next(v for v in cmd if v.startswith("repos/")))
        for cmd, _ in calls
        if cmd[0] == "gh" and "GET" not in cmd
    ]
    assert writes == [
        ("POST", f"repos/{REPO}/issues/12/labels"),
        ("DELETE", f"repos/{REPO}/issues/12/labels/risk%3A%20medium"),
        ("DELETE", f"repos/{REPO}/issues/13/labels/risk%3A%20medium"),
        ("DELETE", f"repos/{REPO}/issues/14/labels/risk%3A%20high"),
        ("DELETE", f"repos/{REPO}/issues/15/labels/risk%3A%20low"),
    ]
    assert all("dependencies" not in path for _, path in writes)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda row: row.update(pr="12"),
        lambda row: row.update(head="bad"),
        lambda row: row.update(label="risk: unknown"),
        lambda row: row.update(base="main..other"),
    ],
)
def test_invalid_document_never_writes(module, fake, monkeypatch, mutate, capsys):
    fake[0][("GET", f"repos/{REPO}/labels?per_page=100&page=1")] = [
        {"name": label} for label in module.RISK_LABELS
    ]
    fake[0][("GET", f"repos/{REPO}/pulls/12")] = pr()
    row = {"pr": 12, "head": SHA, "label": "risk: low", "rules": [], "state": "ok"}
    mutate(row)
    monkeypatch.setenv("LABELS", json.dumps([row]))
    assert module.main(["apply", "--repo", REPO]) == 1
    assert "Invalid" in capsys.readouterr().err
    assert not any("POST" in cmd or "DELETE" in cmd for cmd, _ in fake[1])


def test_missing_label_and_bad_json_never_write(module, fake, monkeypatch, capsys):
    replies, calls = fake
    monkeypatch.setenv("LABELS", "not-json")
    assert module.main(["apply", "--repo", REPO]) == 1
    assert calls == []
    monkeypatch.setenv(
        "LABELS",
        json.dumps([{"pr": 12, "head": SHA, "label": "risk: high", "rules": [], "state": "ok"}]),
    )
    replies[("GET", f"repos/{REPO}/labels?per_page=100&page=1")] = [{"name": "risk: low"}]
    replies[("GET", f"repos/{REPO}/pulls/12")] = pr()
    assert module.main(["apply", "--repo", REPO]) == 1
    assert "Repository risk labels are missing" in capsys.readouterr().err
    assert not any("POST" in cmd or "DELETE" in cmd for cmd, _ in calls)


@pytest.mark.parametrize("changed", [pr(head="b" * 40), pr(state="closed")])
def test_changed_or_closed_pr_skips_writes(module, fake, monkeypatch, changed):
    replies, calls = fake
    replies[("GET", f"repos/{REPO}/labels?per_page=100&page=1")] = [
        {"name": label} for label in module.RISK_LABELS
    ]
    replies[("GET", f"repos/{REPO}/pulls/12")] = changed
    monkeypatch.setenv(
        "LABELS",
        json.dumps([{"pr": 12, "head": SHA, "label": "risk: high", "rules": [], "state": "ok"}]),
    )
    assert module.main(["apply", "--repo", REPO]) == 0
    assert not any("POST" in cmd or "DELETE" in cmd for cmd, _ in calls)


@pytest.mark.parametrize("changed_files", [-1, "1"])
def test_invalid_changed_file_count_is_an_error_before_compare(module, fake, changed_files):
    replies, calls = fake
    replies[("GET", comparison())] = {"files": files()}
    entry = module.classify_one(REPO, pr(changed_files=changed_files), Path("test.py"))
    assert (entry["state"], entry["reason"], entry["label"]) == ("error", "api", None)
    assert not any("/compare/" in str(cmd) for cmd, _ in calls)
    assert not any(cmd[0] == "python3" for cmd, _ in calls)


@pytest.mark.parametrize(
    "number,head",
    [
        ("12", SHA),  # not an int, though its digits pass the number pattern
        (0, SHA),  # an int, but not a pull request number
        (12, None),  # no head SHA string
        (12, "A" * 40),  # a string, but not a lowercase 40-hex SHA
    ],
)
def test_invalid_pull_request_identity_fails_the_run(
    module, fake, tmp_path, monkeypatch, capsys, number, head
):
    replies, calls = fake
    replies[("GET", f"repos/{REPO}/pulls?state=open&per_page=100&page=1")] = [
        pr(number=number, head=head)
    ]
    replies[("GET", f"repos/{REPO}/compare/{'b' * 40}...{head}")] = {"files": files()}
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    assert module.main(["classify", "--repo", REPO, "--pr", "", "--script", "test.py"]) == 1
    assert "Invalid pull request identity" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()
    assert not any("/compare/" in str(cmd) for cmd, _ in calls)
