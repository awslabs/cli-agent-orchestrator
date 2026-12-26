"""``cao-stop-hook``, run as the installed program (#1648 slice 3, part 3c).

Claude Code reads exit code 2 from a Stop hook as "don't stop", so every path here must exit 0. It
reads standard output as the hook's answer, so that must stay empty unless work is handed over.
"""

import ast
import json
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from test.api.test_backlog import WORKPLACE, isolated  # noqa: F401
from test.api.test_backlog_attempts import rows
from test.api.test_backlog_conductor import CONDUCTOR, cao, terminal  # noqa: F401
from test.api.test_backlog_wakes import configure
from uuid import uuid4

import pytest

SOURCE = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "cli_agent_orchestrator"
    / "hooks"
    / "stop_hook.py"
)
SCRIPT = Path(sys.executable).with_name("cao-stop-hook")
TERMINAL = "0a1b2c3d"
TOKEN = "stop-hook-token-canary"
STDIN = {"session_id": "session-canary", "transcript_path": "/tmp/x", "stop_hook_active": False}
WORK = {
    "wake_id": "a" * 32,
    "items": [{"key": "a-1", "weight": "light", "title": "One"}],
    "text": 'ready: a-1 (light) "One" [backlog demo wake aaaaaaaaaaaa, as of 14:05Z]\nMay be old.',
}
HOOK_MODULES = {
    "cli_agent_orchestrator",
    "cli_agent_orchestrator.hooks",
    "cli_agent_orchestrator.hooks.stop_hook",
}
CLAIM = f"/backlog/workplaces/demo/wakes/claim?caller_id={TERMINAL}"


# ------------------------------------------------------------------ helpers


@contextmanager
def serving(answer):
    """A loopback server that records each request. ``answer(handler)`` writes the response."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append((self.command, self.path, dict(self.headers.items())))
            try:
                answer(self)
            except OSError:
                pass

        do_GET = do_POST

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.block_on_close = False
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    try:
        yield server.server_address[1], seen
    finally:
        server.shutdown()
        server.server_close()


def replying(body, code=200, **headers):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()

    def answer(handler):
        handler.send_response(code)
        for name, value in headers.items():
            handler.send_header(name, value)
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    return answer


def environment(port, **extra):
    env = {
        "PATH": os.defpath,
        "CAO_TERMINAL_ID": TERMINAL,
        "CAO_API_PORT": str(port),
    } | extra
    return {name: value for name, value in env.items() if value is not None}


def run(port, *arguments, stdin=STDIN, env=None, **kwargs):
    data = stdin if isinstance(stdin, bytes) else json.dumps(stdin).encode()
    return subprocess.run(
        [str(SCRIPT), *(arguments or ("--workplace", "demo"))],
        input=data,
        capture_output=True,
        env=environment(port, **(env or {})),
        timeout=20,
        **kwargs,
    )


def not_standard(modules):
    return {name for name in modules if name.split(".")[0] not in sys.stdlib_module_names}


def silent(done):
    assert (done.returncode, done.stdout, done.stderr) == (0, b"", b"")


# ------------------------------------------------------------------ handing work over


def test_ready_work_becomes_one_block_decision():
    with serving(replying(WORK)) as (port, seen):
        done = run(port)
    assert (done.returncode, done.stderr) == (0, b"")
    assert json.loads(done.stdout) == {
        "decision": "block",
        "reason": WORK["text"] + "\nStart one with backlog_start or say why not.",
    }
    ((method, path, headers),) = seen
    assert (method, path) == ("POST", CLAIM)
    assert "Authorization" not in headers
    assert headers["Host"] == f"127.0.0.1:{port}"


def test_each_run_sends_its_own_key_and_nothing_about_the_session():
    """A repeated key would replay the last answer and hand the same work over again."""
    with serving(replying(WORK)) as (port, seen):
        for _ in range(2):
            run(port)
    first, second = (headers["Idempotency-Key"] for _, _, headers in seen)
    assert first != second
    from cli_agent_orchestrator.services.backlog.models import IDEMPOTENCY_ADAPTER

    for key in (first, second):
        assert key.startswith("stop-") and IDEMPOTENCY_ADAPTER.validate_python(key) == key
    assert "session-canary" not in repr(seen) and "/tmp/x" not in repr(seen)


def test_a_long_reason_is_cut_and_any_text_stays_one_json_object():
    with serving(replying(WORK | {"text": "é\u2028\x1b[31m" * 400})) as (port, _):
        done = run(port, env={"LC_ALL": "C", "PYTHONIOENCODING": "ascii"})
    assert done.returncode == 0 and done.stdout.isascii()
    assert len(json.loads(done.stdout)["reason"]) == 1_000


@pytest.mark.parametrize("arguments", [("--workplace", "demo"), ("--workplace=demo",)])
def test_both_spellings_of_the_argument_work(arguments):
    with serving(replying(WORK)) as (port, seen):
        assert run(port, *arguments).stdout
    assert len(seen) == 1


# ------------------------------------------------------------------ the exit matrix


@pytest.mark.parametrize(
    "answer",
    [
        replying({"detail": "Not Found"}, 404),
        replying(WORK, 500),
        replying(WORK, 201),
        replying(WORK, 401),
        replying(WORK, 403),
        replying({"items": []}),
        replying({"items": [], "reason": "busy"}),
        replying({"items": [], "reason": "error"}),
        replying({"items": [], "mode": "dry_run"}),
        replying({"items": [], "text": "ready: nothing"}),
        replying({"items": "a-1", "text": "ready: a-1"}),
        replying({"items": [{"key": "a-1"}]}),
        replying({"items": [{"key": "a-1"}], "text": None}),
        replying({"items": [{"key": "a-1"}], "text": " \n"}),
        replying([WORK]),
        replying(b"null"),
        replying(b"<html>not json</html>"),
        replying(b"\xff\xfe\x00"),
        replying(b"[" * 60_000),
        replying(b""),
        replying(json.dumps(WORK | {"pad": "x" * 2_000_000}).encode()),
        lambda handler: handler.wfile.write(b"garbage\r\n\r\n"),
        lambda handler: handler.connection.shutdown(socket.SHUT_RDWR),
    ],
    ids=[
        "404",
        "500",
        "201",
        "401",
        "403",
        "empty",
        "busy",
        "error",
        "dry_run",
        "no_items",
        "items_not_a_list",
        "no_text",
        "null_text",
        "blank_text",
        "array",
        "null",
        "html",
        "not_utf8",
        "deep",
        "no_body",
        "huge",
        "not_http",
        "dropped",
    ],
)
def test_any_other_answer_is_silent(answer):
    with serving(answer) as (port, seen):
        silent(run(port))
    assert len(seen) == 1


def test_a_server_that_is_down_is_silent():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        silent(run(probe.getsockname()[1]))


def test_a_redirect_is_not_followed():
    with serving(replying(WORK)) as (other, elsewhere):
        location = f"http://127.0.0.1:{other}{CLAIM}"
        for code in (302, 307):
            with serving(replying(b"", code, Location=location)) as (port, _):
                silent(run(port))
    assert elsewhere == []


@pytest.mark.parametrize(
    "arguments",
    [
        ("--workplace",),
        ("--workplace", ""),
        ("--workplace="),
        ("--workplace", "Bad_Slug"),
        ("--workplace", "../demo"),
        ("--workplace", "demo\n"),
        ("--workplace", "d" * 65),
        ("--workplace", "demo", "--unknown"),
        ("--unknown",),
        ("--help",),
        ("--version",),
        ("demo",),
        ("-h",),
    ],
    ids=repr,
)
def test_a_bad_argument_is_silent_and_calls_nothing(arguments):
    arguments = (arguments,) if isinstance(arguments, str) else arguments
    with serving(replying(WORK)) as (port, seen):
        silent(run(port, *arguments))
    assert seen == []


def test_no_argument_is_silent_and_calls_nothing():
    with serving(replying(WORK)) as (port, seen):
        done = subprocess.run(
            [str(SCRIPT)], input=b"{}", capture_output=True, env=environment(port), timeout=20
        )
        silent(done)
    assert seen == []


@pytest.mark.parametrize(
    "stdin",
    [
        b"",
        b"not json",
        b"[]",
        b"null",
        b"\xff\xff",
        b"[" * 100_000,
        b'{"stop_hook_active": false, "x": "' + b"x" * (1 << 20) + b'"}',
        {"stop_hook_active": True},
        {"stop_hook_active": "yes"},
    ],
    ids=["empty", "text", "array", "null", "bytes", "deep", "huge", "active", "active_text"],
)
def test_bad_or_continuing_input_is_silent_and_calls_nothing(stdin):
    with serving(replying(WORK)) as (port, seen):
        silent(run(port, stdin=stdin))
    assert seen == []


@pytest.mark.parametrize("value", [None, "", "0A1B2C3D", "0a1b2c3", "0a1b2c3d\n", "0a1b2c3d&x=1"])
def test_without_a_cao_terminal_it_is_silent_and_calls_nothing(value):
    with serving(replying(WORK)) as (port, seen):
        silent(run(port, env={"CAO_TERMINAL_ID": value}))
    assert seen == []


@pytest.mark.parametrize("value", ["", "http", "0", "70000", "-1", "98 89"])
def test_a_bad_port_is_silent(value):
    # An empty port means the default. Nothing may reach a real server, so no terminal id then.
    silent(run(value, env={"CAO_TERMINAL_ID": None} if value == "" else None))


def test_an_error_inside_is_silent(tmp_path):
    """Even an import that fails: a module with a needed name, found first, raises."""
    for module in ("json", "http"):
        broken = tmp_path / module
        (broken / module).mkdir(parents=True)
        (broken / module / "__init__.py").write_text("raise RuntimeError('broken')\n")
        with serving(replying(WORK)) as (port, seen):
            silent(run(port, env={"PYTHONPATH": str(broken)}))
        assert seen == []


@pytest.mark.parametrize("closed", ["<&-", ">&-", "2>&-", "<&- >&- 2>&-"])
@pytest.mark.parametrize("debug", [None, "1"])
def test_closed_streams_still_exit_0(closed, debug):
    with serving(replying(WORK)) as (port, _):
        done = subprocess.run(
            ["/bin/sh", "-c", f'"$0" --workplace demo {closed}', str(SCRIPT)],
            input=json.dumps(STDIN).encode(),
            capture_output=True,
            env=environment(port, CAO_HOOK_DEBUG=debug),
            timeout=20,
        )
    assert done.returncode == 0
    if "2>&-" == closed:
        assert json.loads(done.stdout)["decision"] == "block"
    else:
        assert done.stdout == b""


def test_a_reader_that_has_gone_still_exits_0():
    with serving(replying(WORK)) as (port, seen):
        reader, writer = os.pipe()
        os.close(reader)
        try:
            done = subprocess.run(
                [str(SCRIPT), "--workplace", "demo"],
                input=json.dumps(STDIN).encode(),
                stdout=writer,
                stderr=subprocess.PIPE,
                env=environment(port),
                timeout=20,
            )
        finally:
            os.close(writer)
    assert (done.returncode, done.stderr, len(seen)) == (0, b"", 1)


# ------------------------------------------------------------------ the time limit


def _hang(handler):
    time.sleep(6)


def _trickle(handler):
    handler.send_response(200)
    handler.end_headers()
    for _ in range(40):
        handler.wfile.write(b" ")
        handler.wfile.flush()
        time.sleep(0.15)


@pytest.mark.parametrize("answer", [_hang, _trickle])
def test_a_slow_server_is_given_up_within_the_budget(answer):
    with serving(answer) as (port, seen):
        began = time.monotonic()
        silent(run(port))
        assert time.monotonic() - began < 4.5
    assert len(seen) == 1


@pytest.mark.parametrize("sent", [b"", b'{"stop_hook_active": false'])
@pytest.mark.parametrize("blocked", [False, True], ids=["plain", "alarm_blocked"])
def test_input_that_never_ends_is_given_up_within_the_budget(sent, blocked):
    def block_the_alarm():
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})

    with serving(replying(WORK)) as (port, seen):
        process = subprocess.Popen(
            [str(SCRIPT), "--workplace", "demo"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment(port),
            preexec_fn=block_the_alarm if blocked else None,
        )
        try:
            began = time.monotonic()
            process.stdin.write(sent)
            process.stdin.flush()
            assert process.wait(10) == 0
            assert 2.5 < time.monotonic() - began < 4.5
            assert process.stdout.read() == b"" and process.stderr.read() == b""
        finally:
            process.kill()
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()
            process.wait()
    assert seen == []


@pytest.mark.parametrize(
    ("stdin", "env"),
    [({"stop_hook_active": True}, {}), (STDIN, {"CAO_TERMINAL_ID": None})],
    ids=["continuing", "not_a_cao_terminal"],
)
def test_a_stop_without_a_claim_costs_no_request_and_no_cao_import(stdin, env):
    """The common cases for every turn end on the machine. This counts the work, not the seconds."""
    program = (
        "import os, sys\n"
        "before, leave = set(sys.modules), os._exit\n"
        "def report(code):\n"
        "    print(*(set(sys.modules) - before), file=sys.stderr, flush=True)\n"
        "    leave(code)\n"
        "os._exit = report\n"
        "from cli_agent_orchestrator.hooks.stop_hook import main\n"
        "main()\n"
    )
    with serving(replying(WORK)) as (port, seen):
        done = subprocess.run(
            [sys.executable, "-c", program, "--workplace", "demo"],
            input=json.dumps(stdin).encode(),
            capture_output=True,
            env=environment(port, **env),
            timeout=20,
        )
    assert (done.returncode, done.stdout, seen) == (0, b"", [])
    assert not_standard(done.stderr.decode().split()) == HOOK_MODULES


# ------------------------------------------------------------------ the local token


@pytest.mark.parametrize(
    ("value", "sent"),
    [(None, None), ("", None), ("  ", None), (TOKEN, TOKEN), (f" {TOKEN}\n", TOKEN)],
)
def test_the_token_goes_to_the_local_server_only_when_set(value, sent):
    with serving(replying(WORK)) as (port, seen):
        done = run(port, env={"CAO_AUTH_LOCAL_TOKEN": value})
    assert seen[0][2].get("Authorization") == (f"Bearer {sent}" if sent else None)
    assert TOKEN.encode() not in done.stdout + done.stderr


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "0.0.0.0", "", None])
def test_every_name_of_this_machine_reaches_the_loopback_address(host):
    with serving(replying(WORK)) as (port, seen):
        assert run(port, env={"CAO_API_HOST": host}).stdout
    assert seen[0][2]["Host"] == f"127.0.0.1:{port}"


@pytest.mark.parametrize(
    "host",
    [
        "10.0.0.1",
        "169.254.169.254",
        "example.com",
        "localhost.example.com",
        "127.0.0.1.example.com",
        "127.0.0.1@example.com",
        "127.0.0.1:80",
        "::",
        "fe80::1",
        "2130706433",
    ],
)
def test_no_other_host_is_ever_contacted(host, monkeypatch):
    import http.client
    import io

    from cli_agent_orchestrator.hooks import stop_hook

    made = []
    monkeypatch.setattr(http.client, "HTTPConnection", lambda *a, **k: made.append((a, k)))
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(STDIN).encode())))
    for name, value in environment(1, CAO_API_HOST=host, CAO_AUTH_LOCAL_TOKEN=TOKEN).items():
        monkeypatch.setenv(name, value)
    assert stop_hook.run(["--workplace", "demo"], time.monotonic() + 3) == "not a loopback host"
    assert made == []


def test_debug_names_the_outcome_and_never_the_token():
    bad = TOKEN + "\nInjected: yes"
    with serving(replying(WORK, 503)) as (port, seen):
        done = run(port, env={"CAO_HOOK_DEBUG": "1", "CAO_AUTH_LOCAL_TOKEN": TOKEN})
        assert (done.returncode, done.stdout) == (0, b"")
        assert done.stderr == b"cao-stop-hook: HTTP 503\n"
        # http.client's own error would quote the header it refuses.
        done = run(port, env={"CAO_HOOK_DEBUG": "1", "CAO_AUTH_LOCAL_TOKEN": bad})
        assert (done.returncode, done.stdout) == (0, b"")
        assert done.stderr == b"cao-stop-hook: ValueError\n"
        silent(run(port, env={"CAO_HOOK_DEBUG": "0", "CAO_AUTH_LOCAL_TOKEN": bad}))
    assert len(seen) == 1


# ------------------------------------------------------------------ what it is made of


def test_it_imports_the_standard_library_only():
    names = set()
    for node in ast.walk(ast.parse(SOURCE.read_text())):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            names.add(node.module)
    assert names and {name.split(".")[0] for name in names} <= sys.stdlib_module_names
    loaded = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; before = set(sys.modules)\n"
            "import cli_agent_orchestrator.hooks.stop_hook\n"
            "print(*(set(sys.modules) - before))",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert not_standard(loaded) == HOOK_MODULES


def test_it_is_an_installed_console_script():
    from importlib.metadata import entry_points

    scripts = {entry.name: entry.value for entry in entry_points(group="console_scripts")}
    assert scripts["cao-stop-hook"] == "cli_agent_orchestrator.hooks.stop_hook:main"


def test_the_documented_command_exits_0_when_the_program_is_missing(tmp_path):
    docs = (SOURCE.parents[3] / "docs" / "backlog.md").read_text()
    command = "cao-stop-hook --workplace SLUG || true"
    assert f'"command": "{command}"' in docs
    done = subprocess.run(
        ["/bin/sh", "-c", command], capture_output=True, env={"PATH": str(tmp_path)}, timeout=20
    )
    assert (done.returncode, done.stdout) == (0, b"")


# ------------------------------------------------------------------ with a real server


@contextmanager
def live_server():
    """The real app on a free loopback port, over the test's own database and home."""
    import uvicorn

    from cli_agent_orchestrator.api import main

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(main.app, log_level="warning"))
        thread = threading.Thread(target=server.run, args=([listener],), daemon=True)
        thread.start()
        deadline = time.monotonic() + 30
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started
        try:
            yield listener.getsockname()[1]
        finally:
            server.should_exit = True
            thread.join(30)
            assert not thread.is_alive()


def call(port, method, path, body=None):
    import http.client

    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    try:
        headers = {"Content-Type": "application/json", "Idempotency-Key": uuid4().hex}
        connection.request(method, path, json.dumps(body or {}), headers)
        response = connection.getresponse()
        data = response.read()
        assert response.status < 300, data
        return json.loads(data)
    finally:
        connection.close()


def one_ready_item(port, tmp_path):
    from test.api.test_backlog import ARTIFACT

    call(port, "POST", "/backlog/workplaces", {"slug": "demo", "root": str(tmp_path)})
    terminal(CONDUCTOR, profile="cao_conductor", cwd=str(tmp_path))
    call(port, "PUT", f"{WORKPLACE}/conductor", {"terminal_id": CONDUCTOR})
    item = {"key": "a-1", "title": "Fix the sweep", "check": ARTIFACT, "weight": "light"}
    call(port, "POST", f"{WORKPLACE}/requests", {"kind": "add", "priority": 0, **item})
    call(port, "POST", f"{WORKPLACE}/requests", {"kind": "approve", "key": "a-1"})
    call(port, "POST", f"{WORKPLACE}/refresh")


@pytest.mark.parametrize("token", [None, TOKEN])
def test_end_to_end_the_work_is_handed_over_once(cao, tmp_path, monkeypatch, token):
    database, settings, _ = cao
    configure(settings, {"mode": "on"}, mcp=True)
    with live_server() as port:
        one_ready_item(port, tmp_path)
        if token:
            monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", token)
        own = {"CAO_TERMINAL_ID": CONDUCTOR, "CAO_AUTH_LOCAL_TOKEN": token}
        silent(run(port, env=own | {"CAO_TERMINAL_ID": TERMINAL}))
        first = run(port, env=own)
        # The same turn's input again: the work was handed over, so this stop is let through.
        silent(run(port, env=own))
        # The command the note names works as printed, in the conductor's own terminal.
        (command,) = re.findall("`(.+)`", json.loads(first.stdout)["reason"])
        program, *arguments = shlex.split(command)
        listed = subprocess.run(
            [str(SCRIPT.with_name(program)), *arguments],
            capture_output=True,
            text=True,
            env=environment(port, **own, CAO_HOME_DIR=str(tmp_path), HOME=str(tmp_path)),
            timeout=60,
        )
        monkeypatch.delenv("CAO_AUTH_LOCAL_TOKEN", raising=False)
        wake = call(port, "GET", "/backlog/status?workplace=demo")["wake"]
    assert (first.returncode, first.stderr) == (0, b"")
    assert listed.returncode == 0, listed.stderr
    assert "a-1" in listed.stdout and "Fix the sweep" in listed.stdout
    answer = json.loads(first.stdout)
    assert answer["decision"] == "block"
    assert answer["reason"].startswith('ready: a-1 (light) "Fix the sweep" [backlog demo wake ')
    assert answer["reason"].endswith("\nStart one with backlog_start or say why not.")
    assert (wake["hook"]["last_result"], wake["hook"]["calls_since_start"]) == ("empty", 2)
    assert rows(database, "SELECT path, status FROM backlog_wakes") == [("stop_hook", "claimed")]


@pytest.mark.parametrize(
    ("wake", "mcp"),
    [
        (None, True),
        ({"mode": "off"}, True),
        ({"mode": "bogus"}, True),
        ({"mode": "on"}, False),
        ({"mode": "dry_run"}, False),
        ("no_backlog", False),
    ],
)
def test_with_wakes_not_on_a_real_server_keeps_the_hook_silent(cao, tmp_path, wake, mcp):
    database, settings, _ = cao
    if wake == "no_backlog":
        settings.write_text(json.dumps({"backlog": {"enabled": False}}))
    else:
        configure(settings, wake, mcp=mcp)
    with live_server() as port:
        if wake != "no_backlog":
            one_ready_item(port, tmp_path)
        silent(run(port, env={"CAO_TERMINAL_ID": CONDUCTOR}))
