"""Classify open pull requests and apply only informational risk labels."""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

RISK_LABELS = ("risk: low", "risk: medium", "risk: high")
PR_RE = re.compile(r"[1-9][0-9]{0,9}\Z")
SHA_RE = re.compile(r"[0-9a-f]{40}\Z")
REF_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,199}\Z")
RULE_RE = re.compile(r"[a-z_]+\Z")
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")


def api(path, method="GET", payload=None):
    command = ["gh", "api", "--method", method, path]
    options = {"text": True, "capture_output": True, "check": False}
    if payload is not None:
        command.extend(["--input", "-"])
        options["input"] = json.dumps(payload)
    result = subprocess.run(command, **options)
    if result.returncode:
        raise ValueError(f"GitHub API request failed: {method} {path}")
    try:
        return json.loads(result.stdout) if result.stdout.strip() else None
    except ValueError as error:
        raise ValueError(f"GitHub API response was not JSON: {path}") from error


def pages(path, max_pages=100):
    result = []
    separator = "&" if "?" in path else "?"
    for page in range(1, max_pages + 1):
        batch = api(f"{path}{separator}per_page=100&page={page}")
        if not isinstance(batch, list):
            raise ValueError("GitHub API response was not a list")
        result.extend(batch)
        if len(batch) < 100:
            return result, False
    return result, True


def pinned_files(repo, base, head):
    if not isinstance(base, str) or not SHA_RE.fullmatch(base):
        raise ValueError("Invalid base SHA")
    response = api(f"repos/{repo}/compare/{base}...{head}")
    entries = response["files"]
    if not isinstance(entries, list):
        raise ValueError("Invalid compare files")
    files = []
    for item in entries:
        file = {
            "path": item["filename"],
            "additions": item["additions"],
            "deletions": item["deletions"],
        }
        if "previous_filename" in item:
            file["previous_path"] = item["previous_filename"]
        files.append(file)
    return files, len(files) >= 300


def check_rate_limit(required):
    remaining = rate_remaining()
    if type(remaining) is not int or remaining < required:
        raise ValueError("GitHub API rate limit budget is insufficient")


def rate_remaining():
    remaining = api("rate_limit")["resources"]["core"]["remaining"]
    if type(remaining) is not int or remaining < 0:
        raise ValueError("Invalid GitHub API rate limit")
    return remaining


def valid_ref(ref):
    return (
        isinstance(ref, str)
        and REF_RE.fullmatch(ref) is not None
        and ".." not in ref
        and "//" not in ref
        and not ref.endswith(("/", ".", ".lock"))
    )


def has_risk_label(pull):
    return any(label["name"] in RISK_LABELS for label in pull["labels"])


def entry_for(pull):
    number, head = pull["number"], pull["head"]["sha"]
    if (
        type(number) is not int
        or not PR_RE.fullmatch(str(number))
        or not isinstance(head, str)
        or not SHA_RE.fullmatch(head)
    ):
        raise ValueError("Invalid pull request identity")
    entry = {
        "pr": number,
        "head": head,
        "label": None,
        "rules": [],
        "state": "error",
        "had_risk": has_risk_label(pull),
    }
    if valid_ref(pull["base"]["ref"]):
        entry["base"] = pull["base"]["ref"]
    return entry


def valid_pr_input(value):
    return value == "" or PR_RE.fullmatch(value) is not None


def verify_codeowners(script):
    command = [
        "python3",
        "-c",
        "import runpy,sys; runpy.run_path(sys.argv[1])['owned_patterns']()",
        str(script),
    ]
    result = subprocess.run(
        command,
        text=True,
        capture_output=True,
        check=False,
        env={"PATH": os.environ.get("PATH", "")},
    )
    if result.returncode:
        raise ValueError("Main's CODEOWNERS cannot be parsed by the risk classifier")


def classify_one(repo, pull, script):
    entry = entry_for(pull)
    try:
        if "base" not in entry:
            raise ValueError("Invalid base ref")
        if "changed_files" in pull and (
            type(pull["changed_files"]) is not int or pull["changed_files"] < 0
        ):
            raise ValueError("Invalid changed file count")
        files, truncated = pinned_files(repo, pull["base"]["sha"], entry["head"])
        if not truncated:
            entry["files_count"] = len(files)
        if truncated or not files:
            entry.update(state="refused", reason="truncated" if truncated else "empty")
            return entry
        result = subprocess.run(
            ["python3", str(script)],
            input=json.dumps(files),
            text=True,
            capture_output=True,
            check=False,
            env={"PATH": os.environ.get("PATH", "")},
        )
        if result.returncode:
            entry.update(state="refused", reason="rejected")
            return entry
        try:
            answer = json.loads(result.stdout.splitlines()[0])
            label, rules = answer["label"], answer["rules"]
            if (
                label not in RISK_LABELS
                or not isinstance(rules, list)
                or not all(isinstance(rule, str) and RULE_RE.fullmatch(rule) for rule in rules)
            ):
                raise ValueError("Invalid classification result")
        except (ValueError, KeyError, TypeError, IndexError):
            entry["reason"] = "invalid_output"
            raise
        entry.update(state="ok", label=label, rules=rules)
    except (ValueError, KeyError, TypeError, IndexError, OSError):
        entry.setdefault("reason", "api")
    return entry


def classify(repo, selected, script):
    if not valid_pr_input(selected):
        raise ValueError("Invalid PR number")
    verify_codeowners(script)
    remaining = rate_remaining()
    if remaining < 10:
        raise ValueError("GitHub API rate limit budget is insufficient")
    if selected:
        pulls = [api(f"repos/{repo}/pulls/{selected}")]
        remaining -= 1
        if pulls[0]["state"] != "open":
            raise ValueError("Requested PR is not open")
    else:
        pulls, truncated = pages(f"repos/{repo}/pulls?state=open")
        remaining -= (len(pulls) // 100) + 1
        if truncated:
            raise ValueError("Open PR list exceeded pagination limit")
    reserve = 2 * sum(has_risk_label(pull) for pull in pulls) + 10
    if remaining < reserve:
        raise ValueError("GitHub API rate limit budget is insufficient")
    results = []
    budgeted = False
    apply_extra = 0
    for pull in pulls:
        if (
            not budgeted
            and remaining - 1 - apply_extra - (2 if has_risk_label(pull) else 4) < reserve
        ):
            budgeted = True
        if budgeted:
            entry = entry_for(pull)
            entry.update(state="refused", reason="budget")
        else:
            entry = classify_one(repo, pull, script)
            remaining -= 1
            if entry["state"] == "ok":
                apply_extra += 2 if entry["had_risk"] else 4
        results.append(entry)
    output = os.environ["GITHUB_OUTPUT"]
    summary = os.environ["GITHUB_STEP_SUMMARY"]
    with open(output, "a", encoding="utf-8") as stream:
        stream.write("labels=" + json.dumps(results, separators=(",", ":")) + "\n")
    with open(summary, "a", encoding="utf-8") as stream:
        stream.write("| PR | State | Reason | Label | Rules |\n| --- | --- | --- | --- | --- |\n")
        for entry in results:
            stream.write(
                f"| #{entry['pr']} | {entry['state']} | {entry.get('reason', '')} | {entry['label'] or ''} | {', '.join(entry['rules'])} |\n"
            )
    return 0


def validate_entries(raw):
    entries = json.loads(raw)
    if not isinstance(entries, list):
        raise ValueError("Expected a list of classifications")
    numbers = set()
    for entry in entries:
        if (
            not isinstance(entry, dict)
            or not {"pr", "head", "label", "rules", "state"} <= entry.keys()
        ):
            raise ValueError("Invalid classification entry")
        number, head, label, rules, state = (
            entry[key] for key in ("pr", "head", "label", "rules", "state")
        )
        if type(number) is not int or not PR_RE.fullmatch(str(number)) or number in numbers:
            raise ValueError("Invalid or duplicate PR number")
        numbers.add(number)
        if not isinstance(head, str) or not SHA_RE.fullmatch(head):
            raise ValueError("Invalid head SHA")
        if state not in ("ok", "refused", "error") or (state == "ok") != (label in RISK_LABELS):
            raise ValueError("Invalid state or label")
        if state != "ok" and label is not None:
            raise ValueError("Unexpected label")
        if not isinstance(rules, list) or not all(
            isinstance(rule, str) and RULE_RE.fullmatch(rule) for rule in rules
        ):
            raise ValueError("Invalid rules")
        if state == "refused" and entry.get("reason") not in (
            "empty",
            "truncated",
            "rejected",
            "budget",
        ):
            raise ValueError("Invalid refusal reason")
        if state == "error" and entry.get("reason") not in (None, "api", "invalid_output"):
            raise ValueError("Invalid error reason")
        expected = {"pr", "head", "label", "rules", "state"}
        if "base" in entry:
            if not valid_ref(entry["base"]):
                raise ValueError("Invalid base ref")
            expected.add("base")
        if "had_risk" in entry:
            if type(entry["had_risk"]) is not bool:
                raise ValueError("Invalid risk-label presence")
            expected.add("had_risk")
        if "files_count" in entry:
            if type(entry["files_count"]) is not int or not 0 <= entry["files_count"] < 300:
                raise ValueError("Invalid compared file count")
            expected.add("files_count")
        if state == "refused" or (state == "error" and "reason" in entry):
            expected.add("reason")
        if entry.keys() != expected or (state != "ok" and rules):
            raise ValueError("Unexpected classification fields")
    return entries


def apply(repo, raw):
    entries = validate_entries(raw)
    check_rate_limit(
        6
        + sum(
            4 if entry["state"] == "ok" else 2
            for entry in entries
            if entry.get("had_risk", True) or entry["state"] == "ok"
        )
    )
    existing, truncated = pages(f"repos/{repo}/labels")
    if truncated or not set(RISK_LABELS) <= {label["name"] for label in existing}:
        raise ValueError("Repository risk labels are missing")
    errors = False
    for entry in entries:
        if entry["state"] == "error" or entry.get("reason") == "budget":
            errors = True
        if entry.get("had_risk") is False and entry["state"] != "ok":
            continue
        number = entry["pr"]
        try:
            pull = api(f"repos/{repo}/pulls/{number}")
            if pull["state"] != "open" or pull["head"]["sha"] != entry["head"]:
                continue
            if "base" in entry and pull["base"]["ref"] != entry["base"]:
                continue
            mismatch = (
                "files_count" in entry
                and entry["state"] == "ok"
                and (
                    type(pull["changed_files"]) is not int
                    or pull["changed_files"] != entry["files_count"]
                )
            )
            if mismatch:
                errors = True
            current = {label["name"] for label in pull["labels"]} & set(RISK_LABELS)
            desired = None if mismatch else entry["label"]
            endpoint = f"repos/{repo}/issues/{number}/labels"
            if desired is not None and desired not in current:
                api(endpoint, "POST", {"labels": [desired]})
            for label in RISK_LABELS:
                if label in current and label != desired:
                    api(endpoint + "/" + quote(label, safe=""), "DELETE")
        except (ValueError, KeyError, TypeError, IndexError, OSError) as error:
            print(f"Risk labeling failed for #{number}: {type(error).__name__}", file=sys.stderr)
            errors = True
    return int(errors)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("classify", "apply"):
        sub = commands.add_parser(command)
        sub.add_argument("--repo", required=True)
        if command == "classify":
            sub.add_argument("--pr", required=True)
            sub.add_argument("--script", type=Path, required=True)
    arguments = parser.parse_args(argv)
    try:
        if not REPO_RE.fullmatch(arguments.repo):
            raise ValueError("Invalid repository")
        if arguments.command == "classify":
            return classify(arguments.repo, arguments.pr, arguments.script)
        return apply(arguments.repo, os.environ["LABELS"])
    except (ValueError, KeyError, TypeError, OSError) as error:
        print(f"Risk labeling failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
