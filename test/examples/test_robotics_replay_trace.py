"""The robotics replay trace, its leak rule and its page (#1166).

The trace is a MOCK run of the hierarchical-factory example recorded through the CAO Dojo's own
scrubber and leak rule. This file holds what is specific to it:

* **Leak rule with a negative control.** The published trace passes ``trace_leaks.check``, and
  each mutation below injects one leak into a copy of it and asserts that the rule fires, at the
  path where the leak was put. A check that cannot fail on a leaky trace proves nothing, so a
  deleted rule fails its own case. The cases are the two gaps the scrubber used to have (raw
  ids inside a ``STATE_DELTA`` value and in ``metadata.cao.sender/receiver``), plus a raw
  run-plane ``runId`` and a host name. The machine's own login and host name are pinned to
  neutral values here (see ``_neutral_runner_identity``).
* **The side log** has no path, e-mail address, dotted host name, long hex id, IPv4 address,
  AWS access-key id or bearer token, and a mutated copy is refused (a single-label host name
  reads like a word and is not).
* **Content.** The supervisor's calls follow the factory example's ``factory_supervisor.md``:
  three assigns and no handoff, every call closed, one approval resumed with
  ``approved: true``, every party a ``terminal-N`` token, and the line balanced by one
  ``send_message`` to west's manager, kept in the side log.
* **What the recorder writes.** ``tools/replay_output.py`` is run here: a leaky trace or log
  writes neither file, and the ``send_message`` frames are split off exactly.
* **The page.** ``replay.html`` and ``replay-rows.js`` are static, dependency-free readers. The
  page's DOM writes are checked against an allow-list, with a negative control per refused sink.
  The row builder and the page are run under ``node`` on the real trace (``must_run("unit")``:
  the gated CI leg fails rather than skips without ``node``); the node suite pins all 28 rows.
"""

from __future__ import annotations

import ast
import copy
import importlib.util
import json
import os
import re
import shutil
import signal
import string
import subprocess
import sys
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from .cao_dojo_trace_support import trace_leaks
from .cao_dojo_trace_support import trace_scrub as scrub
from .test_cao_dojo_trace_replay import frame_extras, lifecycle_errors, runs_of

ROOT = Path(__file__).resolve().parents[2] / "examples" / "ui" / "ag-ui" / "robotics-replay"
TRACE = ROOT / "trace" / "robotics-mock-trace.ndjson"
LOG = ROOT / "trace" / "factory-command-log.json"
PAGE = ROOT / "replay.html"
ROWS_JS = ROOT / "replay-rows.js"
ROWS_TESTS = ROOT / "replay-rows.test.mjs"
RECORDER = ROOT / "tools" / "record_robotics_trace.py"
OUTPUT = ROOT / "tools" / "replay_output.py"
RUN_SH = ROOT / "tools" / "run.sh"
FACTORY = ROOT.parents[2] / "showcases" / "robotics" / "hierarchical-factory"
NODE = shutil.which("node")

# L3 matches the machine's own login and host name, read at call time. The committed trace
# holds the private server's profile list (``developer``, ``reviewer``, ``supervisor``,
# ``local`` ...), which are some people's logins, and that is not a leak of this machine.
# Whether a trace leaks the identity of the machine that RECORDED it is checked by the
# recorder, unpinned, before it writes; here a neutral identity is pinned so these tests mean
# the same on every machine (panel review F11).
NEUTRAL_LOGIN = "cao-replay-test-login"
NEUTRAL_HOST = "cao-replay-test-host"


@pytest.fixture(autouse=True)
def _neutral_runner_identity(monkeypatch):
    monkeypatch.setattr(trace_leaks, "_username", lambda: NEUTRAL_LOGIN)
    monkeypatch.setattr(trace_leaks, "_hostnames", lambda: [NEUTRAL_HOST])


def _bearer_sample() -> str:
    """A bearer-shaped value, built at run time so no credential-shaped literal is committed."""
    return "Bearer " + "sk-" + "live-" + string.ascii_lowercase[:24]


Records = List[Dict[str, Any]]


def load() -> Tuple[Dict[str, Any], Records]:
    meta, records = scrub.parse(TRACE.read_bytes())
    return copy.deepcopy(meta), copy.deepcopy(records)


def join(meta: Dict[str, Any], records: Records) -> bytes:
    lines = [scrub.dumps({"_meta": meta})] + [scrub.dumps(r) for r in records]
    return ("\n".join(lines) + "\n").encode("utf-8")


def stream_frames(records: Records, ftype: str) -> List[Dict[str, Any]]:
    return [r["frame"] for r in records if r["plane"] == "stream" and r["frame"]["type"] == ftype]


# --- The published trace is clean, and the rule can fail ---------------------------


def test_the_published_trace_has_no_leak_finding():
    findings = trace_leaks.check(TRACE.read_bytes())
    assert findings == [], trace_leaks.format_findings(findings)


def test_the_published_trace_is_what_the_scrubber_writes():
    """Normalising the parsed records again changes nothing: the file is the scrubber's output."""
    meta, records = load()
    assert scrub.normalise(meta, records) == TRACE.read_bytes()


def _leak_state_delta_id(records: Records) -> str:
    for r in records:
        frame = r.get("frame") or {}
        for op in frame.get("delta") or []:
            if op.get("path") == "/terminals" and op.get("value"):
                op["value"][0]["id"] = "e327d8c9a1b2"
                return f"$.frame.delta[{frame['delta'].index(op)}].value[0].id"
    raise AssertionError("no STATE_DELTA /terminals op in the trace")


def _leak_sender(records: Records) -> str:
    for r in records:
        cao = ((r.get("frame") or {}).get("metadata") or {}).get("cao") or {}
        if "sender" in cao:
            cao["sender"] = "c0ffee11deadbeef"
            return "$.frame.metadata.cao.sender"
    raise AssertionError("no sender in the trace")


def _leak_run_id(records: Records) -> str:
    for r in records:
        frame = r.get("frame") or {}
        if "runId" in frame and r["plane"] == "run":
            frame["runId"] = "9f3a6b2c-1d4e-4f50-8a7b-2c3d4e5f6a7b"
            return "$.frame.runId"
    raise AssertionError("no run-plane runId in the trace")


def _leak_runner_host(records: Records) -> str:
    for r in records:
        frame = r.get("frame") or {}
        for op in frame.get("delta") or []:
            if op.get("path") == "/terminals" and op.get("value"):
                op["value"][0]["runner_id"] = "build-box-3.internal"
                return f"$.frame.delta[{frame['delta'].index(op)}].value[0].runner_id"
    raise AssertionError("no STATE_DELTA /terminals op in the trace")


@pytest.mark.parametrize(
    "mutate,rule",
    [
        (_leak_state_delta_id, "L5"),
        (_leak_sender, "L17"),
        (_leak_run_id, "L17"),
        (_leak_runner_host, "L15"),
    ],
    ids=["state-delta-id", "metadata-sender", "run-id", "runner-host"],
)
def test_a_deliberately_leaky_trace_is_refused(mutate, rule):
    """Negative control: the same trace with one leak injected must produce a finding."""
    meta, records = load()
    path = mutate(records)
    findings = trace_leaks.check(join(meta, records))
    assert findings, f"the leak rule found nothing in a trace with a leak at {path}"
    assert any(f.rule_id == rule and f.json_path == path for f in findings), (
        rule,
        path,
        [(f.rule_id, f.json_path) for f in findings],
    )


def test_the_mutations_are_the_only_change():
    """Without a mutation the same round trip is clean, so a finding above is the mutation's."""
    meta, records = load()
    assert trace_leaks.check(join(meta, records)) == []


# --- The side log -------------------------------------------------------------------

LOG_VALUE = re.compile(r"^[A-Za-z0-9 _.,;()-]*$")
DOTTED = re.compile(r"[A-Za-z0-9-]+\.[A-Za-z][A-Za-z0-9-]*")
HEX8 = re.compile(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{8,}(?![0-9A-Fa-f])")
IPV4 = re.compile(r"(?<![0-9.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![0-9.])")
AWS_KEY_ID = re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])")
BEARER = re.compile(r"(?i)\bbearer\s+\S{8,}")
DENY_NAMES = ("DOTTED", "HEX8", "IPV4", "AWS_KEY_ID", "BEARER")


def log_findings(log: Dict[str, Any]) -> List[str]:
    out: List[str] = []

    def walk(value: Any, path: str) -> None:
        if isinstance(value, dict):
            for k, v in value.items():
                walk(v, f"{path}.{k}")
        elif isinstance(value, list):
            for i, v in enumerate(value):
                walk(v, f"{path}[{i}]")
        elif isinstance(value, str):
            # Read through globals() so a test can disable one pattern by name.
            deny = [globals()[name] for name in DENY_NAMES]
            if not LOG_VALUE.match(value) or any(p.search(value) for p in deny):
                out.append(path)

    walk(log, "$")
    return out


def test_the_command_log_holds_no_path_email_dotted_host_id_ip_or_token():
    assert log_findings(json.loads(LOG.read_text(encoding="utf-8"))) == []


@pytest.mark.parametrize(
    "value, rule",
    [
        ("/" + "Us" + "ers/someone/work", LOG_VALUE),  # a path: "/" is outside plain words
        ("a@b", LOG_VALUE),  # an e-mail address
        ("build-box-3.internal", DOTTED),  # a host name with a domain, nothing else odd
        ("my-laptop.local", DOTTED),
        ("e327d8c9a1b2", HEX8),  # a long hex id, plain characters only
        ("10.0.0.12", IPV4),  # an IPv4 address: digits and dots pass every other rule
        ("AKIA" + "IOSFODNN7EXAMPLE", AWS_KEY_ID),  # AWS's documented example key id
        (_bearer_sample(), BEARER),  # plain characters, no hex run
    ],
    ids=[
        "path",
        "email",
        "dotted-host",
        "dotted-host-local",
        "hex-id",
        "ipv4",
        "aws-key-id",
        "bearer-token",
    ],
)
def test_a_leaky_command_log_is_refused_by_the_rule_that_names_it(value, rule, monkeypatch):
    """Each value is refused, and only that rule refuses it: with the rule disabled it passes."""
    log = json.loads(LOG.read_text(encoding="utf-8"))
    log["commands"][0]["arguments"][0] = value
    assert log_findings(log), value
    never = re.compile(r"(?!x)x")  # matches nothing
    for name in ("LOG_VALUE",) + DENY_NAMES:
        if globals()[name] is rule:
            monkeypatch.setitem(
                globals(), name, re.compile(r".*") if name == "LOG_VALUE" else never
            )
    assert log_findings(log) == [], f"{value} is refused by a rule other than the one named"


def _output_module() -> Any:
    """``tools/replay_output.py``: stdlib only, so it is imported and run here."""
    spec = importlib.util.spec_from_file_location("robotics_replay_output", OUTPUT)
    assert spec and spec.loader, "tools/replay_output.py is missing"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_recorder_and_this_file_use_the_same_command_log_rule():
    """Drift guard: the rule the recorder applies (``replay_output``) has this file's patterns,
    applies all of them, and refuses and passes the same values this file's rule does."""
    ns = vars(_output_module())
    assert ns["_LOG_VALUE"].pattern == LOG_VALUE.pattern
    assert [p.pattern for p in ns["_LOG_DENY"]] == [globals()[n].pattern for n in DENY_NAMES]
    for name in DENY_NAMES:
        assert ns["_" + name].pattern == globals()[name].pattern, name
    # The recorder uses that rule and keeps no copy of its own.
    recorder = RECORDER.read_text(encoding="utf-8")
    assert "import replay_output as output" in recorder
    assert "_LOG_VALUE" not in recorder and "def command_log_findings" not in recorder
    log = json.loads(LOG.read_text(encoding="utf-8"))
    assert ns["command_log_findings"](log) == []
    for value in (
        "/" + "Us" + "ers/someone/work",
        "a@b",
        "build-box-3.internal",
        "e327d8c9a1b2",
        "10.0.0.12",
        "AKIA" + "IOSFODNN7EXAMPLE",
        _bearer_sample(),
    ):
        leaky = copy.deepcopy(log)
        leaky["commands"][0]["arguments"][0] = value
        assert ns["command_log_findings"](leaky) == ["$.commands[0].arguments[0]"], value
        assert log_findings(leaky) == ["$.commands[0].arguments[0]"], value
    for value in ("buildhost", "motion_not_approved", "16", "0.5", "1.2.3"):
        plain = copy.deepcopy(log)
        plain["commands"][0]["arguments"][0] = value
        assert ns["command_log_findings"](plain) == [], value


@pytest.mark.parametrize("value", ["buildhost", "done", "motion_not_approved", "form-1"])
def test_plain_words_pass_including_a_single_label_host_name(value):
    """A single-label host name cannot be told from a word, so it is not refused (documented)."""
    log = json.loads(LOG.read_text(encoding="utf-8"))
    log["commands"][0]["arguments"][0] = value
    assert log_findings(log) == []


# --- What the trace records -----------------------------------------------------------


def test_meta_names_a_mock_recording_of_a_clean_build():
    meta, _ = load()
    assert meta["mode"] == "mock" and meta["provider"] == "mock_cli"
    assert meta["captures"] == ["robotics-mock"]
    assert meta["cao_build_dirty"] is False
    assert re.fullmatch(r"[0-9a-f]{40}", meta["cao_build"])


def test_three_assigns_and_no_handoff_each_opened_and_closed():
    """factory_supervisor.md: assign each manager once, never handoff (panel review F1)."""
    _, records = load()
    starts = stream_frames(records, "TOOL_CALL_START")
    ends = stream_frames(records, "TOOL_CALL_END")
    assert [f["toolCallName"] for f in starts] == ["assign", "assign", "assign"]
    # Four seats: the supervisor and one manager per team. No fifth seat.
    seats = {
        f["metadata"]["cao"]["terminalId"]
        for f in stream_frames(records, "SUBAGENT_STARTED")
        if f["metadata"]["cao"].get("terminalId")
    }
    assert len(seats) == 4, sorted(seats)
    assert sorted(f["toolCallId"] for f in ends) == sorted(f["toolCallId"] for f in starts)
    assert {f["metadata"]["cao"]["closedBy"] for f in ends} == {"completion"}


def test_the_line_is_balanced_by_one_send_message_to_west_kept_in_the_side_log():
    """factory_supervisor.md step 5: a blocked team's own manager gets a send_message. That
    call reaches the stream as CUSTOM cao.message_dispatched, which the Dojo leak rule refuses,
    so the side log holds it and the trace does not; the pace change follows it."""
    profile = (FACTORY / "factory_supervisor.md").read_text(encoding="utf-8")
    assert "Do not use `handoff`" in profile
    assert "Call `send_message` with the `terminal_id` of the blocked team's manager" in profile
    _, records = load()
    assert not [
        r for r in records if (r.get("frame") or {}).get("name") == "cao.message_dispatched"
    ]
    log = json.loads(LOG.read_text(encoding="utf-8"))
    assert [(m["from"], m["to"], m["tool"]) for m in log["messages"]] == [
        ("supervisor", "west", "send_message")
    ]
    (message,) = log["messages"]
    assert message["delivery"] == "delivered"
    assert message["after_tool_calls"] == len(stream_frames(records, "TOOL_CALL_START")) == 3
    (pace,) = [c for c in log["commands"] if c["operation"] == "set_pace"]
    assert pace["actor_zone"] == "west" and pace["after_tool_calls"] == message["after_tool_calls"]
    assert message["sim_seconds"] <= pace["sim_seconds"]


def test_the_approval_is_raised_then_resumed_with_approved_true():
    _, records = load()
    cards = [
        f["value"]["props"]
        for f in stream_frames(records, "CUSTOM")
        if f["value"]["component"] == "approval_card"
    ]
    # Raised once, then resolved twice: first "expired", then "approve".
    assert len(cards) == 3, cards
    assert cards[0].get("options") == ["approve", "deny"] and "resolved" not in cards[0]
    assert [(c.get("resolved"), c.get("outcome")) for c in cards[1:]] == [
        (True, "expired"),
        (True, "approve"),
    ]
    assert len({c["interrupt_id"] for c in cards}) == 1
    resumes = [r for r in records if r["dir"] == "request" and r["request"]["resume"]]
    assert len(resumes) == 1 and resumes[0]["request"]["resume"][0]["payload"] == {"approved": True}
    # The order on the wire: card raised, run resumed, then both resolutions.
    card_seqs = [
        r["seq"]
        for r in records
        if r["plane"] == "stream"
        and r["frame"]["type"] == "CUSTOM"
        and r["frame"]["value"]["component"] == "approval_card"
    ]
    assert card_seqs[0] < resumes[0]["seq"] < card_seqs[1] < card_seqs[2]


def test_every_party_is_a_terminal_token():
    _, records = load()
    for frame in stream_frames(records, "TOOL_CALL_START"):
        cao = frame["metadata"]["cao"]
        assert re.fullmatch(r"terminal-\d+", cao["sender"]), cao
        assert re.fullmatch(r"terminal-\d+", cao["receiver"]), cao


def test_every_run_is_lifecycle_legal_and_sdk_described():
    _, records = load()
    runs = runs_of(records)
    assert set(runs) == {"robotics-run-1", "robotics-run-2"}
    for name, frames in runs.items():
        assert lifecycle_errors(frames) == [], name
        for frame in frames:
            assert frame_extras(frame) == [], (name, frame["type"])


def test_the_factory_ended_with_every_team_done():
    log = json.loads(LOG.read_text(encoding="utf-8"))
    assert log["final_team_status"] == {"west": "done", "middle": "done", "east": "done"}
    assert log["label"].startswith("MOCK agents")


# --- The page and the recorder ---------------------------------------------------------

# The page's DOM writes, as an allow-list rather than a list of refused substrings: a sink that
# is not named here (insertAdjacentHTML, DOMParser, createContextualFragment, srcdoc ...) fails.
# This is a static check over the page's own markup and inline script, with comments and
# string literals masked; the node suite also runs the page against a fake DOM.
ALLOWED_HTML_ATTRS: Dict[str, set] = {
    "html": {"lang"},
    "head": set(),
    "meta": {"charset", "name", "content"},
    "title": set(),
    "link": {"rel", "href"},
    "style": set(),
    "body": set(),
    "header": set(),
    "h1": set(),
    "button": {"id", "type"},
    "main": set(),
    "p": {"id", "class", "aria-live", "role"},
    "span": {"class"},
    "ol": {"id"},
    "script": {"src"},
}
ALLOWED_PROP_WRITES = {"className", "textContent", "disabled"}
ALLOWED_METHODS = {
    "getElementById",
    "createElement",
    "setAttribute",
    "appendChild",
    "slice",
    "forEach",
    "addEventListener",
    "text",
    "all",
    "then",
    "catch",
    "parseNdjson",
    "buildRows",
    "parse",
    "keys",
    "map",
    "join",
}
ALLOWED_CONSTRUCTORS = {"Error"}
ALLOWED_BARE_CALLS = {"Error", "fetch", "setInterval", "clearInterval", "String"}
JS_KEYWORDS = {"function", "if", "for", "while", "switch", "return", "catch", "typeof"}
BUILDER_FORBIDDEN = ("document", "window", "globalThis", "fetch", "eval", "Function", "import")
_ID = r"[A-Za-z_$][\w$]*"
_ASSIGN = r"\s*(?:\*\*|<<|>>>?|&&|\|\||\?\?|[-+*/%&|^])?=(?!=)"


def _strip_js(src: str) -> Tuple[str, str]:
    """Return (code without comments, the same with every string literal emptied)."""
    plain: List[str] = []
    masked: List[str] = []
    i = 0
    while i < len(src):
        c = src[i]
        if src.startswith("//", i):
            i = src.find("\n", i) if "\n" in src[i:] else len(src)
        elif src.startswith("/*", i):
            i = src.index("*/", i) + 2
        elif c in "\"'`":
            j = i + 1
            while src[j] != c:
                j += 2 if src[j] == "\\" else 1
            plain.append(src[i : j + 1])
            masked.append(c + c)
            i = j + 1
        else:
            plain.append(c)
            masked.append(c)
            i += 1
    return "".join(plain), "".join(masked)


def _call_args(code: str, name: str) -> List[str]:
    """The argument text of every call to ``name`` in ``code`` (balanced parentheses)."""
    found = []
    for m in re.finditer(rf"(?<![\w$]){re.escape(name)}\s*\(", code):
        depth, j = 1, m.end()
        while depth:
            depth += {"(": 1, ")": -1}.get(code[j], 0)
            j += 1
        found.append(code[m.end() : j - 1])
    return found


class _PageMarkup(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.errors: List[str] = []
        self.inline: List[str] = []
        self._in_inline = False

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Any]]) -> None:
        attr_map = dict(attrs)
        if tag not in ALLOWED_HTML_ATTRS:
            self.errors.append(f"tag <{tag}>")
            return
        extra = sorted(set(attr_map) - ALLOWED_HTML_ATTRS[tag])
        if extra:
            self.errors.append(f"attribute(s) {extra} on <{tag}>")
        if tag == "link" and attr_map != {"rel": "icon", "href": "data:,"}:
            self.errors.append(f"link {attr_map}")
        if tag == "script":
            if attr_map and attr_map != {"src": "replay-rows.js"}:
                self.errors.append(f"script {attr_map}")
            self._in_inline = not attr_map
            if self._in_inline:
                self.inline.append("")

    def handle_data(self, data: str) -> None:
        if self._in_inline:
            self.inline[-1] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._in_inline = False


def _page_dom_errors(page: str) -> List[str]:
    markup = _PageMarkup()
    markup.feed(page)
    errors = list(markup.errors)
    if len(markup.inline) != 1:
        return errors + [f"{len(markup.inline)} inline scripts"]
    plain, masked = _strip_js(markup.inline[0])
    writes = set(re.findall(rf"\.\s*({_ID}){_ASSIGN}", masked)) - ALLOWED_PROP_WRITES
    errors += [f"property write .{w}" for w in sorted(writes)]
    if re.search(rf"\]{_ASSIGN}|\]\s*\(", masked):
        errors.append("computed property write or call")
    methods = set(re.findall(rf"\.\s*({_ID})\s*\(", masked)) - ALLOWED_METHODS
    errors += [f"method .{m}()" for m in sorted(methods)]
    ctors = set(re.findall(rf"\bnew\s+({_ID})", masked)) - ALLOWED_CONSTRUCTORS
    errors += [f"new {c}" for c in sorted(ctors)]
    local = set(re.findall(rf"\bfunction\s+({_ID})", masked))
    bare = set(re.findall(rf"(?<![\w$.])({_ID})\s*\(", masked))
    bare -= ALLOWED_BARE_CALLS | JS_KEYWORDS | local
    errors += [f"call {b}()" for b in sorted(bare)]
    for args in _call_args(plain, "createElement"):
        if not re.fullmatch(r'\s*"(?:span|li)"\s*', args):
            errors.append(f"createElement({args})")
    for args in _call_args(plain, "setAttribute"):
        if not re.match(r'\s*"data-kind"\s*,', args):
            errors.append(f"setAttribute({args})")
    for args in _call_args(plain, "fetch"):
        if re.search(r"\b(?:method|body)\s*:", args):
            errors.append(f"fetch({args})")
    for args in _call_args(plain, "setInterval"):
        if not re.match(rf"\s*{_ID}\s*,", args):
            errors.append(f"setInterval({args})")
    return errors


def test_the_page_writes_to_the_dom_only_through_the_allowed_sinks():
    assert _page_dom_errors(PAGE.read_text(encoding="utf-8")) == []


def test_the_row_builder_has_no_dom_network_or_eval():
    _, masked = _strip_js(ROWS_JS.read_text(encoding="utf-8"))
    for word in BUILDER_FORBIDDEN:
        assert not re.search(rf"(?<![\w$]){word}(?![\w$])", masked), word
    assert set(re.findall(rf"\bnew\s+({_ID})", masked)) <= ALLOWED_CONSTRUCTORS


# Negative controls: each puts one refused sink into a copy of the page.
_SINK = "d.textContent = text;"
REFUSED_SINKS = [
    ("insertAdjacentHTML", _SINK, 'd.insertAdjacentHTML("beforeend", text);'),
    ("DOMParser", _SINK, 'd.appendChild(new DOMParser().parseFromString(text, "text/html").body);'),
    (
        "createContextualFragment",
        _SINK,
        "d.appendChild(document.createRange().createContextualFragment(text));",
    ),
    ("srcdoc-property", _SINK, "d.srcdoc = text;"),
    ("srcdoc-attribute", _SINK, 'd.setAttribute("srcdoc", text);'),
    ("innerHTML", _SINK, "d.innerHTML = text;"),
    ("innerHTML-compound", _SINK, "d.innerHTML += text;"),
    ("innerHTML-computed-write", _SINK, 'd["innerHTML"] = text;'),
    ("insertAdjacentHTML-computed-call", _SINK, 'd["insertAdjacentHTML"]("beforeend", text);'),
    (
        "createElement-iframe",
        'var d = document.createElement("span");',
        'var d = document.createElement("iframe");',
    ),
    ("eval", _SINK, "d.textContent = eval(text);"),
    ("new-Function", _SINK, 'd.textContent = new Function("return " + text)();'),
    (
        "fetch-POST",
        'fetch(path, { credentials: "omit" })',
        'fetch(path, { credentials: "omit", method: "POST" })',
    ),
    ("setInterval-string", "setInterval(advance, DELAY_MS)", 'setInterval("advance()", DELAY_MS)'),
    (
        "iframe-srcdoc-markup",
        '<ol id="rows"></ol>',
        '<ol id="rows"></ol>\n<iframe srcdoc="<b>x</b>"></iframe>',
    ),
    (
        "setAttribute-onclick",
        'li.setAttribute("data-kind", row.kind);',
        'li.setAttribute("onclick", row.kind);',
    ),
]


@pytest.mark.parametrize(
    ("anchor", "replacement"),
    [(a, r) for _, a, r in REFUSED_SINKS],
    ids=[name for name, _, _ in REFUSED_SINKS],
)
def test_the_dom_allow_list_refuses_each_markup_sink(anchor, replacement):
    page = PAGE.read_text(encoding="utf-8")
    assert page.count(anchor) == 1, anchor
    assert _page_dom_errors(page.replace(anchor, replacement)), replacement


def test_the_page_reads_only_the_two_files_beside_it():
    text = PAGE.read_text(encoding="utf-8")
    assert 'var TRACE = "trace/robotics-mock-trace.ndjson"' in text
    assert 'var LOG = "trace/factory-command-log.json"' in text
    assert TRACE.is_file() and LOG.is_file()


def test_the_recorder_uses_the_dojo_scrubber_and_leak_rule_unmodified():
    """It must call them, and must not patch, wrap or replace either."""
    text = RECORDER.read_text(encoding="utf-8")
    assert "ts.normalise(" in text
    assert (
        "output.write_outputs(a.out, a.cmdlog, data, cmdlog, leak_check, format_findings)" in text
    )
    for patch in ("ts.classify =", "scrub.classify =", "_walk =", "def normalise", "def classify"):
        assert patch not in text, patch


@pytest.mark.must_run("unit")
@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_row_builder_agrees_with_counts_taken_from_the_file():
    script = (
        "const R=require(process.argv[1]),fs=require('fs');"
        "const t=R.parseNdjson(fs.readFileSync(process.argv[2],'utf8'));"
        "const l=JSON.parse(fs.readFileSync(process.argv[3],'utf8'));"
        "console.log(JSON.stringify(R.buildRows(t.records,l.commands,l.messages)));"
    )
    out = subprocess.run(
        [NODE, "-e", script, str(ROWS_JS), str(TRACE), str(LOG)],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout
    rows = json.loads(out)
    _, records = load()
    log = json.loads(LOG.read_text(encoding="utf-8"))

    kinds = [r["kind"] for r in rows]
    n_starts = len(stream_frames(records, "TOOL_CALL_START"))
    n_ends = len(stream_frames(records, "TOOL_CALL_END"))
    n_agents = len(stream_frames(records, "SUBAGENT_STARTED")) + len(
        stream_frames(records, "SUBAGENT_FINISHED")
    )
    n_cards = sum(
        1 for f in stream_frames(records, "CUSTOM") if f["value"]["component"] == "approval_card"
    )
    n_resumes = sum(len(r["request"]["resume"]) for r in records if r["dir"] == "request")
    assert kinds.count("call") == n_starts + n_ends + len(log["messages"]) == 7
    assert kinds.count("agent") == n_agents
    assert kinds.count("approval") == n_cards + n_resumes
    assert kinds.count("factory") == len(log["commands"])
    # Stream rows keep file order; side-log rows (factory commands, messages) carry no seq.
    seqs = [r["seq"] for r in rows if r["seq"] is not None]
    assert seqs == sorted(seqs)
    # The supervisor's send_message comes right before the pace change it caused.
    labels = [r["label"] for r in rows]
    assert labels.index("west: set_pace(pace-1, 8)") == (
        labels.index("supervisor -> west: send_message") + 1
    ), labels
    # A factory command follows the tool call whose ordinal it names.
    for i, row in enumerate(rows):
        if row["kind"] == "factory" and row["after"] > 0:
            earlier = [
                r for r in rows[:i] if r["kind"] == "call" and r.get("ordinal") == row["after"]
            ]
            assert earlier, row


# The row builder's own node suite: a bad trace file fails with a named error (empty, no
# _meta line, truncated last line), a side-log entry without a usable after_tool_calls is
# refused, odd commands render, side-log entries are placed by tool call, the committed files
# give exactly the 28 expected rows, and the page itself, run against a fake DOM, shows those
# rows and shows none when the side log has no final_team_status. Every case is named here,
# and the guard below requires exactly these, so deleting or renaming one fails (panel
# review F16).
ROWS_SUITE_CASES = (
    "the committed trace parses: the _meta line is the header, the rest are records",
    "an empty trace is refused as having no _meta line",
    "a trace whose first record is not _meta is refused, not read with a record as header",
    "a truncated last line names its line number",
    "a factory command without arguments renders as an empty call",
    "nested arguments are joined with a comma and a space",
    "a side-log entry without a whole-number after_tool_calls is refused by name",
    "a side-log message is placed by its tool call and sim time, before a command at the same time",
    "the committed trace and side log build exactly the 28 expected rows",
    "the page renders the 28 expected rows through textContent and reads both files without credentials",
    "a side log without final_team_status leaves the page empty, with the error shown",
)


@pytest.mark.must_run("unit")
@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_row_builder_node_suite_passes():
    out = subprocess.run(
        [NODE, "--test", "--test-reporter=tap", ROWS_TESTS.name],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert out.returncode == 0, out.stdout + out.stderr
    assert "not ok" not in out.stdout, out.stdout
    # Exactly the named cases ran and passed: a deleted, renamed or unnamed case fails.
    ran = re.findall(r"(?m)^ok \d+ - (.+)$", out.stdout)
    assert sorted(ran) == sorted(ROWS_SUITE_CASES), (ran, ROWS_SUITE_CASES)
    assert re.search(rf"(?m)^1\.\.{len(ROWS_SUITE_CASES)}$", out.stdout), out.stdout


# ---------------------------------------------------------------------------
# The recorder must not write a trace with a lifecycle it opened but did not close
# (local review, 2026-11-23). The stream listener appends on a daemon thread, so
# the closing records can arrive after the scenario's last step.
# ---------------------------------------------------------------------------


def _lifecycle_module() -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "robotics_replay_lifecycle", ROOT / "tools" / "replay_lifecycle.py"
    )
    assert spec and spec.loader, "tools/replay_lifecycle.py is missing"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _stream_frames() -> List[Dict[str, Any]]:
    out = []
    for line in TRACE.read_text(encoding="utf-8").splitlines()[1:]:
        rec = json.loads(line)
        if rec.get("plane") == "stream":
            out.append(rec["frame"])
    return out


def test_the_committed_trace_has_no_unclosed_lifecycle() -> None:
    assert _lifecycle_module().unclosed(_stream_frames()) == []


@pytest.mark.parametrize("drop", ["TOOL_CALL_END", "SUBAGENT_FINISHED"])
def test_a_missing_closing_record_is_reported(drop: str) -> None:
    frames = _stream_frames()
    i = max(n for n, f in enumerate(frames) if f.get("type") == drop)
    del frames[i]
    left = _lifecycle_module().unclosed(frames)
    assert len(left) == 1 and drop in left[0]


def test_the_wait_returns_once_a_held_closing_record_is_appended() -> None:
    """A listener whose closing record is still in flight: the wait polls until the
    daemon-thread append lands, and only then returns."""
    import threading

    lc = _lifecycle_module()
    frames = _stream_frames()
    held = frames.pop(max(n for n, f in enumerate(frames) if f.get("type") == "TOOL_CALL_END"))
    live: List[Dict[str, Any]] = list(frames)
    seen_unclosed = threading.Event()

    def _deliver() -> None:
        assert seen_unclosed.wait(5)
        live.append(held)

    def _frames() -> List[Dict[str, Any]]:
        snapshot = list(live)
        if lc.unclosed(snapshot):
            seen_unclosed.set()
        return snapshot

    worker = threading.Thread(target=_deliver, daemon=True)
    worker.start()
    lc.wait_until_closed(_frames, 5.0, what="closing records")
    worker.join(5)
    assert lc.unclosed(list(live)) == []


def test_the_wait_fails_loudly_when_a_closing_record_never_arrives() -> None:
    lc = _lifecycle_module()
    frames = _stream_frames()
    del frames[max(n for n, f in enumerate(frames) if f.get("type") == "TOOL_CALL_END")]
    import threading

    outcome: Dict[str, Any] = {}

    def _run() -> None:
        try:
            lc.wait_until_closed(lambda: list(frames), 0.3, what="closing records")
            outcome["returned"] = True
        except TimeoutError as exc:
            outcome["error"] = str(exc)

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    worker.join(5)  # the bound is 0.3 s; a wait that ignores it fails here, not hangs
    assert not worker.is_alive(), "wait_until_closed ignored its bound"
    assert "TOOL_CALL_END" in outcome.get("error", ""), outcome


def test_every_closing_record_is_a_teardown_frame() -> None:
    """On the ambient stream an assign call is closed only when its terminal or
    session is, so before the session is deleted every tool call AND every subagent run is
    still open: TOOL_CALL_END and SUBAGENT_FINISHED both arrive with the teardown. A wait
    for either before the delete can only time out (fanhongy review of #1482, P1-1)."""
    lc = _lifecycle_module()
    frames = _stream_frames()
    closing = {"TOOL_CALL_END", "SUBAGENT_FINISHED"}
    first = min(n for n, f in enumerate(frames) if f.get("type") in closing)
    teardown = {f.get("type") for f in frames[first:]}
    assert teardown <= closing | {"STATE_DELTA"}, sorted(teardown)
    before_teardown = frames[:first]
    tool_calls = lc.unclosed(before_teardown, ("TOOL_CALL_START",))
    runs = lc.unclosed(before_teardown, ("SUBAGENT_STARTED",))
    assert len(tool_calls) == 3 and all("TOOL_CALL_END" in m for m in tool_calls), tool_calls
    assert runs and all("SUBAGENT_FINISHED" in m for m in runs), runs
    # ``kinds`` selects: the two narrow checks together are exactly the full one.
    assert sorted(lc.unclosed(before_teardown)) == sorted(tool_calls + runs)


def test_the_recorder_waits_for_and_checks_closed_lifecycles_before_writing() -> None:
    """Read from source: the recorder imports mujoco, so it is not imported here."""
    src = RECORDER.read_text(encoding="utf-8")
    scenario = src[src.index("def scenario(") : src.index("\ndef ", src.index("def scenario("))]
    assert "let the stream deliver the closing frames" not in scenario, "a fixed sleep is no wait"
    calls = re.findall(r"_wait_closed\(d, ([^,]+(?:,\))?), ", scenario)
    assert calls == ["tuple(lifecycle.PAIRS)"], (
        "one wait, after the teardown, over every pair: no closing record can arrive "
        "before the session is deleted",
        calls,
    )
    assert scenario.index("requests.delete(") < scenario.index("_wait_closed(d, tuple(")
    helper = src[src.index("def _wait_closed(") :]
    assert "lifecycle.wait_until_closed(" in helper[: helper.index("\ndef ")]
    main = src[src.index("def main(") :]
    start = main.index("left = lifecycle.unclosed(frames)")
    write = main.index("output.write_outputs(")
    assert start < write, "the check must run before the write"
    split = main.index("kept, mismatch = output.split_dispatched(frames, d.message_receivers)")
    assert split < start < write
    # The mismatch branch itself is pinned, as ``if unfinished:`` is below: ``if False:`` or a
    # deleted branch would leave the call in place and write a trace the side log disagrees with.
    assert re.match(
        r"[^\n]*\n        if mismatch:\n            print\([^\n]+\)\n            return 2\n",
        main[split:],
    ), "main must refuse (return 2) a send_message mismatch before writing"
    # The trace is built from the split result, never from the raw frames, so a
    # cao.message_dispatched frame cannot reach it.
    assert "output.merge_run_records(kept, " in main and "enumerate(frames)" not in main
    assert "for i, f in kept:" not in main, "the merge lives in replay_output, where it is tested"
    # main writes the two files only through write_outputs (tested below), never directly.
    for direct in ("a.out.write", "a.cmdlog.write"):
        assert direct not in main, direct
    lines = [ln.strip() for ln in main[start:].splitlines()[:4]]
    assert (
        lines[1] == "if left:" and "return 2" in lines[2:4]
    ), "main must refuse (return 2) a trace with an open lifecycle before writing it"


# ---------------------------------------------------------------------------
# What the recorder writes and refuses (tools/replay_output.py, panel review F8 and F1).
# ---------------------------------------------------------------------------


def test_write_outputs_writes_both_files_when_both_checks_pass(tmp_path):
    out = _output_module()
    log = json.loads(LOG.read_text(encoding="utf-8"))
    trace, cmdlog = tmp_path / "t.ndjson", tmp_path / "l.json"
    rc = out.write_outputs(
        trace, cmdlog, TRACE.read_bytes(), log, trace_leaks.check, trace_leaks.format_findings
    )
    assert rc == 0
    assert trace.read_bytes() == TRACE.read_bytes()
    assert json.loads(cmdlog.read_text(encoding="utf-8")) == log


@pytest.mark.parametrize("leaky", ["trace", "log"])
def test_write_outputs_refuses_before_writing_either_file(tmp_path, leaky, capsys):
    """A leak in either file: return 2 and write NEITHER file, so nothing leaky reaches the
    out dir even for a moment."""
    out = _output_module()
    meta, records = load()
    log = json.loads(LOG.read_text(encoding="utf-8"))
    if leaky == "trace":
        _leak_sender(records)
    else:
        log["commands"][0]["arguments"][0] = "build-box-3.internal"
    trace, cmdlog = tmp_path / "t.ndjson", tmp_path / "l.json"
    rc = out.write_outputs(
        trace, cmdlog, join(meta, records), log, trace_leaks.check, trace_leaks.format_findings
    )
    assert rc == 2
    assert not trace.exists() and not cmdlog.exists(), sorted(p.name for p in tmp_path.iterdir())
    printed = capsys.readouterr().out
    assert ("L17" in printed) if leaky == "trace" else ("command log refused" in printed)


def _dispatched(receiver: str) -> Dict[str, Any]:
    return {"type": "CUSTOM", "name": "cao.message_dispatched", "value": {"receiver": receiver}}


def test_split_dispatched_removes_exactly_the_logged_send_messages():
    out = _output_module()
    frames = _stream_frames()
    mixed = frames[:3] + [_dispatched("bbbb2222")] + frames[3:]
    kept, error = out.split_dispatched(mixed, ["bbbb2222"])
    assert error == ""
    assert [f for _, f in kept] == frames
    # Each kept frame keeps its stream index, which aligns the run-plane records.
    assert [i for i, _ in kept] == [i for i in range(len(mixed)) if i != 3]


@pytest.mark.parametrize(
    "receivers",
    [[], ["bbbb2222", "bbbb2222"], ["cccc3333"]],
    ids=["unlogged-message", "missing-message", "other-receiver"],
)
def test_split_dispatched_refuses_a_stream_that_does_not_match_the_side_log(receivers):
    out = _output_module()
    frames = _stream_frames()[:3] + [_dispatched("bbbb2222")]
    _, error = out.split_dispatched(frames, receivers)
    assert "cao.message_dispatched" in error


# ---------------------------------------------------------------------------
# The recorder's merge, and the two refusals that stop an unfinished run being written (panel
# P3s F1, F2). The recorder imports mujoco, so what it calls lives in replay_output.py.
# ---------------------------------------------------------------------------


def _run(at: int, name: str) -> Dict[str, Any]:
    return {"_at": at, "rec": {"plane": "run", "name": name}}


def _merged_names(merged: List[Dict[str, Any]]) -> List[str]:
    return [r["frame"]["name"] if r["plane"] == "stream" else r["name"] for r in merged]


def _stream(*indexes: int) -> List[Tuple[int, Dict[str, Any]]]:
    return [(i, {"name": f"s{i}"}) for i in indexes]


def test_merge_puts_a_run_at_the_same_index_as_a_stream_frame_before_that_frame():
    """The ``<=`` case: a run made when n stream frames existed precedes the frame with index n."""
    out = _output_module()
    merged = out.merge_run_records(_stream(0, 1, 2), [_run(1, "r1")], "cap")
    assert _merged_names(merged) == ["s0", "r1", "s1", "s2"]


def test_merge_orders_runs_by_index_and_keeps_the_order_of_equal_indexes():
    out = _output_module()
    runs = [_run(2, "late"), _run(0, "first"), _run(0, "second")]
    merged = out.merge_run_records(_stream(0, 1, 2), runs, "cap")
    assert _merged_names(merged) == ["first", "second", "s0", "s1", "late", "s2"]


def test_merge_follows_stream_indexes_that_have_gaps_from_split_dispatched():
    """``split_dispatched`` drops frames but keeps the original indexes: a run made while the
    dropped frame 1 was the last one goes before the next kept frame, index 2."""
    out = _output_module()
    merged = out.merge_run_records(_stream(0, 2, 3), [_run(1, "r1")], "cap")
    assert _merged_names(merged) == ["s0", "r1", "s2", "s3"]


def test_merge_puts_a_run_past_the_last_frame_at_the_end_and_wraps_stream_frames():
    out = _output_module()
    merged = out.merge_run_records(_stream(0, 1), [_run(5, "tail")], "cap")
    assert _merged_names(merged) == ["s0", "s1", "tail"]
    assert merged[0] == {"capture": "cap", "plane": "stream", "dir": "out", "frame": {"name": "s0"}}
    assert out.merge_run_records([], [], "cap") == []


def test_merge_does_not_change_its_inputs():
    out = _output_module()
    runs = [_run(1, "b"), _run(0, "a")]
    before = copy.deepcopy(runs)
    out.merge_run_records(_stream(0, 1), runs, "cap")
    assert runs == before


def test_a_rejected_command_is_refused_and_an_accepted_one_is_not():
    out = _output_module()
    msg = out.rejected_command("middle", "start_line", {"status": "rejected", "reason": "pace"})
    assert "middle" in msg and "start_line" in msg and "pace" in msg
    for status in ("accepted", "running", "finished", None):
        assert out.rejected_command("west", "set_pace", {"status": status}) == ""


def test_unfinished_teams_names_each_team_that_is_not_done():
    out = _output_module()
    teams = ["east", "middle", "west"]
    done = {"east": "done", "middle": "done", "west": "done"}
    assert out.unfinished_teams(done, teams) == []
    assert out.unfinished_teams({**done, "west": "blocked"}, teams) == ["west=blocked"]
    # A team the observation does not mention is not done, and an empty observation passes nothing.
    assert out.unfinished_teams({"east": "done"}, teams) == ["middle=missing", "west=missing"]
    assert out.unfinished_teams({}, teams) == [f"{t}=missing" for t in teams]


class _Refusal(Exception):
    pass


def _driver_factory(result: Dict[str, Any]):
    """``Driver.factory`` taken out of the recorder's source and run with a fake world, because
    the recorder cannot be imported without mujoco. Its two collaborators are stubbed: ``rt``
    only supplies ``RecorderError`` and ``output`` is the real replay_output."""
    tree = ast.parse(RECORDER.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Driver")
    fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "factory")
    module = ast.Module(body=[fn], type_ignores=[])
    ns: Dict[str, Any] = {
        "Any": Any,
        "Dict": Dict,
        "rt": type("rt", (), {"RecorderError": _Refusal}),
        "output": _output_module(),
    }
    exec(compile(ast.fix_missing_locations(module), str(RECORDER), "exec"), ns)

    class World:
        def start_line(self, actor, *args):
            return result

    driver = type(
        "D",
        (),
        {
            "world": World(),
            "cmd_log": [],
            "tick_seconds": 3,
            "calls": lambda self, kind: 2,
        },
    )()
    return ns["factory"], driver


def test_the_recorders_factory_raises_on_a_rejected_command_after_logging_it():
    factory, d = _driver_factory({"status": "rejected", "reason": "pace out of range"})
    with pytest.raises(_Refusal, match="pace out of range"):
        factory(d, "middle", "start_line", "line-1", 16, 8)
    assert [c["status"] for c in d.cmd_log] == ["rejected"]


def test_the_recorders_factory_returns_an_accepted_result():
    factory, d = _driver_factory({"status": "accepted", "reason": None})
    assert factory(d, "middle", "start_line", "line-1", 16, 8) == {
        "status": "accepted",
        "reason": None,
    }


def test_the_recorders_scenario_refuses_an_unfinished_order_before_teardown():
    """Read from source (the scenario needs a live server): the check follows the floor loop
    and precedes the teardown that ends the session."""
    src = RECORDER.read_text(encoding="utf-8")
    scenario = src[src.index("def scenario(") : src.index("\ndef ", src.index("def scenario("))]
    check = scenario.index("unfinished = output.unfinished_teams(d.outcome, list(FORMATIONS))")
    assert scenario.index("for _ in range(200):") < check < scenario.index("requests.delete(")
    # The branch itself is pinned, not only the raise: ``if False:`` or a changed condition
    # would leave the call and the raise in place and the order unchecked.
    assert re.match(
        r"[^\n]*\n    if unfinished:\n        raise rt\.RecorderError\(",
        scenario[check:],
    )


# ---------------------------------------------------------------------------
# run.sh waits for a server lock only when the recorder cannot have cleaned up (panel P3s F3).
# A fake ``uv`` stands in for the recorder: it makes a server directory without a lock, lets one
# appear after a second, and exits with the code under test.
# ---------------------------------------------------------------------------

_FAKE_UV = """#!/usr/bin/env bash
mkdir -p "$TMPDIR/cao-dojo-trace.t/cao"
( sleep 1; echo '{}' > "$TMPDIR/cao-dojo-trace.t/cao/server.lock" ) </dev/null >/dev/null 2>&1 &
exit "$FAKE_RC"
"""


@pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("perl") is None,
    reason="run.sh needs bash and perl",
)
@pytest.mark.parametrize(
    ("rc", "waits"),
    [(130, False), (137, True), (142, True), (143, True), (1, False), (0, False)],
    ids=["SIGINT-130", "SIGKILL-137", "alarm-142", "SIGTERM-143", "failed-1", "ok-0"],
)
def test_run_sh_skips_the_lock_wait_only_for_sigint(rc, waits, tmp_path):
    checkout = tmp_path / "checkout"
    (checkout / ".venv" / "bin").mkdir(parents=True)
    uv = checkout / ".venv" / "bin" / "uv"
    uv.write_text(_FAKE_UV, encoding="utf-8")
    uv.chmod(0o755)
    env = {
        **os.environ,
        "ROBOTICS_REPLAY_CHECKOUT": str(checkout),
        "FAKE_RC": str(rc),
        "HOME": str(tmp_path),
    }
    started = time.monotonic()
    done = subprocess.run(
        ["bash", str(RUN_SH), str(tmp_path / "out"), "19931"],
        capture_output=True,
        text=True,
        env=env,
        timeout=90,
    )
    elapsed = time.monotonic() - started
    assert done.returncode == rc, done.stderr
    assert ("waiting up to 60 s" in done.stderr) is waits, done.stderr
    if waits:
        assert 0.9 <= elapsed < 30, elapsed  # it waited for the lock, which came after 1 s


# ---------------------------------------------------------------------------
# run.sh's kill guard on every path (workflow review F3 and F4), and its tmux stop message (F5).
# A fake ``uv`` sets up the scratch server directory and exits 1, so no lock wait runs. A live
# process the lock names is a disposable holder started with this interpreter; the test kills
# it in ``finally``. Only the holder whose script is named ``cao-server`` passes the ps check.
# ---------------------------------------------------------------------------

_FAKE_UV_GUARD = """#!/usr/bin/env bash
set -eu
mkdir -p "$TMPDIR/cao-dojo-trace.t/cao"
"$FAKE_PY" "$FAKE_SETUP" "$TMPDIR/cao-dojo-trace.t"
exit 1
"""

_GUARD_SETUP = """import os, socket, subprocess, sys, time
from pathlib import Path
d = Path(sys.argv[1])
lock = d / "cao" / "server.lock"
mode = os.environ["FAKE_MODE"]
if mode == "lock":
    lock.write_text(os.environ["FAKE_LOCK"])
elif mode == "holder":
    ready = Path(os.environ["FAKE_READY"])
    subprocess.Popen(
        [sys.executable, os.environ["FAKE_HOLDER"], str(lock), os.environ["FAKE_HOLD"], str(ready)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    for _ in range(200):
        if ready.exists() and ready.read_text():
            break
        time.sleep(0.05)
elif mode == "socket":
    path = d / "tmux" / "tmux-0" / "default"
    path.parent.mkdir(parents=True)
    s = socket.socket(socket.AF_UNIX)
    s.bind(str(path))
    s.close()
"""

_GUARD_HOLDER = """import fcntl, json, os, sys, time
lock, hold, ready = sys.argv[1], sys.argv[2] == "1", sys.argv[3]
with open(lock, "w") as f:
    json.dump({"pid": os.getpid()}, f)
held = open(lock)
if hold:
    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
with open(ready + ".tmp", "w") as r:
    r.write(str(os.getpid()))
os.replace(ready + ".tmp", ready)
time.sleep(60)
"""

# A python3 first on PATH whose flock fails with ENOLCK, then runs run.sh's helper from stdin.
_ENOLCK_PYTHON3 = """#!{python}
import errno, fcntl, sys
def _flock(*args, **kwargs):
    raise OSError(errno.ENOLCK, "No locks available")
fcntl.flock = _flock
sys.argv = sys.argv[1:]
exec(compile(sys.stdin.read(), "<stdin>", "exec"), {{"__name__": "__main__"}})
"""


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _run_guard(tmp_path: Path, mode: Dict[str, str], shim: bool = False):
    checkout = tmp_path / "checkout"
    (checkout / ".venv" / "bin").mkdir(parents=True)
    uv = checkout / ".venv" / "bin" / "uv"
    uv.write_text(_FAKE_UV_GUARD, encoding="utf-8")
    uv.chmod(0o755)
    setup = tmp_path / "setup.py"
    setup.write_text(_GUARD_SETUP, encoding="utf-8")
    path = os.environ.get("PATH", "")
    if shim:
        bin_dir = tmp_path / "shim"
        bin_dir.mkdir()
        python3 = bin_dir / "python3"
        python3.write_text(_ENOLCK_PYTHON3.format(python=sys.executable), encoding="utf-8")
        python3.chmod(0o755)
        path = f"{bin_dir}{os.pathsep}{path}"
    env = {
        **os.environ,
        "PATH": path,
        "ROBOTICS_REPLAY_CHECKOUT": str(checkout),
        "HOME": str(tmp_path),
        "FAKE_PY": sys.executable,
        "FAKE_SETUP": str(setup),
        **mode,
    }
    return subprocess.run(
        ["bash", str(RUN_SH), str(tmp_path / "out"), "19931"],
        capture_output=True,
        text=True,
        env=env,
        timeout=90,
    )


_NEEDS_BASH_PERL = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("perl") is None,
    reason="run.sh needs bash and perl",
)


@_NEEDS_BASH_PERL
@pytest.mark.parametrize(
    ("lock", "expected"),
    [
        ('{"pid": 0}', "names no usable pid"),
        ('{"pid": 1}', "names no usable pid"),
        ('{"pid": true}', "names no usable pid"),
        ("{", "could not verify"),
    ],
    ids=["pid-0", "pid-1", "pid-true", "corrupt-lock"],
)
def test_run_sh_signals_nothing_for_a_lock_without_a_usable_pid(lock, expected, tmp_path):
    done = _run_guard(tmp_path, {"FAKE_MODE": "lock", "FAKE_LOCK": lock})
    assert done.returncode == 1, done.stderr
    assert expected in done.stderr and "nothing signalled" in done.stderr, done.stderr


@_NEEDS_BASH_PERL
@pytest.mark.parametrize(
    ("script", "hold", "shim", "expected", "survives"),
    [
        ("cao-server", "0", False, "the lock is not held, so the server is gone", True),
        ("holder.py", "1", False, "is not a cao-server", True),
        ("cao-server", "1", False, "stopped the private cao-server (pid {pid})", False),
        ("cao-server", "1", True, "could not verify", True),
    ],
    ids=["unheld-lock", "held-by-another-process", "held-by-the-server", "flock-ENOLCK"],
)
def test_run_sh_kill_guard_signals_only_a_held_lock_naming_a_server(
    script, hold, shim, expected, survives, tmp_path
):
    holder = tmp_path / script
    holder.write_text(_GUARD_HOLDER, encoding="utf-8")
    ready = tmp_path / "holder.pid"
    pid = 0
    try:
        done = _run_guard(
            tmp_path,
            {
                "FAKE_MODE": "holder",
                "FAKE_HOLDER": str(holder),
                "FAKE_HOLD": hold,
                "FAKE_READY": str(ready),
            },
            shim=shim,
        )
        pid = int(ready.read_text())
        assert done.returncode == 1, done.stderr
        assert expected.format(pid=pid) in done.stderr, done.stderr
        if survives:
            assert "nothing signalled" in done.stderr, done.stderr
            assert _alive(pid), "the guard signalled a process it should have left alone"
        else:
            deadline = time.monotonic() + 5
            while _alive(pid) and time.monotonic() < deadline:
                time.sleep(0.1)
            assert not _alive(pid), "the private cao-server was not stopped"
    finally:
        if pid and _alive(pid):
            os.kill(pid, signal.SIGKILL)


@_NEEDS_BASH_PERL
def test_run_sh_does_not_report_a_tmux_server_stopped_when_its_socket_remains(tmp_path):
    done = _run_guard(tmp_path, {"FAKE_MODE": "socket"})
    assert done.returncode == 1, done.stderr
    assert "could not confirm the private tmux server" in done.stderr, done.stderr
    assert "stopped the private tmux server" not in done.stderr, done.stderr


# ---------------------------------------------------------------------------
# Re-recording runs the factory on the MuJoCo it is tested with (panel review F2).
# ---------------------------------------------------------------------------


def test_run_sh_installs_the_versions_the_factory_example_pins():
    import tomllib

    pins = re.findall(r"--with ([A-Za-z0-9_.-]+)==([^\s]+)", RUN_SH.read_text(encoding="utf-8"))
    assert {name for name, _ in pins} == {"mujoco", "pyyaml"}, pins
    factory = tomllib.loads((FACTORY / "pyproject.toml").read_text(encoding="utf-8"))
    deps = dict(d.split("==", 1) for d in factory["project"]["dependencies"] if "==" in d)
    for name, version in pins:
        assert deps.get(name) == version, (name, version, deps.get(name))


# ---------------------------------------------------------------------------
# The clean-trace checks do not depend on the machine (panel review F11).
# ---------------------------------------------------------------------------


def _profile_words() -> List[str]:
    _, records = load()
    snap = stream_frames(records, "STATE_SNAPSHOT")[0]["snapshot"]
    words = {v for p in snap["profiles"] for v in p.values() if isinstance(v, str)}
    return sorted(w for w in words if len(w) >= trace_leaks.L3_MIN_LENGTH)


def test_the_pinned_identity_is_not_a_word_of_the_trace():
    text = TRACE.read_text(encoding="utf-8")
    assert NEUTRAL_LOGIN not in text and NEUTRAL_HOST not in text
    assert trace_leaks._username() == NEUTRAL_LOGIN, "the module fixture must pin the login"


@pytest.mark.parametrize("login", ["developer", "reviewer", "supervisor"])
def test_l3_still_fires_on_a_login_that_is_a_trace_word(login, monkeypatch):
    """Why the pin exists: without it, a contributor whose login is one of the trace's
    profile words would see the published trace flagged. The rule itself stays live."""
    assert login in _profile_words()
    monkeypatch.setattr(trace_leaks, "_username", lambda: login)
    findings = trace_leaks.check(TRACE.read_bytes())
    assert any(f.rule_id == "L3" and ".profiles[" in f.json_path for f in findings), findings
