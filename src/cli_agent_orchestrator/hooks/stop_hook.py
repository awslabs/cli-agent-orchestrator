"""``cao-stop-hook``: hand ready backlog work to the conductor when it ends a turn (#1648).

Claude Code runs this as a Stop hook. It asks the local CAO server for ready work and, when there is
some, prints one "block" decision that keeps the conductor going with it. The server decides
everything: who is the conductor, what is ready and how often it may be handed over.

Claude Code reads exit code 2 as "don't stop" and standard output as the hook's answer. So every
path here exits 0 and prints nothing unless it has work, and none may outlast ``BUDGET_SECONDS``.
It isn't a ``cao`` command, because Click exits 2 for a hidden or unknown one. It imports the
standard library only, and inside the guard, so it starts fast and a failed import ends well too.
"""

import os
import signal
import sys
import time

BUDGET_SECONDS = 3.0
# Left for reading the answer and printing it once the server's time is up.
MARGIN_SECONDS = 0.2
MAX_INPUT = 1 << 20
MAX_ANSWER = 1 << 18
MAX_REASON = 1_000
ASK = "\nStart one with backlog_start or say why not."
ASK_RETURNED = "\nHandle one now or say why not."


def ask(text: str) -> str:
    """The request under the note. Work that only came back can't be started with a tool."""
    return ASK_RETURNED if text.startswith("came back: ") else ASK


def main() -> None:
    """The console script. It always ends the process itself, with exit code 0."""
    try:
        deadline = time.monotonic() + BUDGET_SECONDS
        signal.signal(signal.SIGALRM, lambda *_: os._exit(0))
        signal.setitimer(signal.ITIMER_REAL, BUDGET_SECONDS)
        # A parent may have left the alarm blocked.
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})
        _debug(run(sys.argv[1:], deadline))
    except BaseException as exc:
        # The type only: a message can quote the header it was about.
        _debug(type(exc).__name__)
    finally:
        os._exit(0)


def _debug(outcome: str) -> None:
    if os.environ.get("CAO_HOOK_DEBUG") == "1":
        sys.stderr.write(f"cao-stop-hook: {outcome}\n")
        sys.stderr.flush()


def run(arguments: list[str], deadline: float) -> str:
    """Ask for work and print it. The return value names the outcome, for ``CAO_HOOK_DEBUG``."""
    import http.client
    import json
    import re

    # Not argparse: it prints help to standard output, and usage errors to standard error.
    if len(arguments) == 1 and arguments[0].startswith("--workplace="):
        arguments = arguments[0].split("=", 1)
    if len(arguments) != 2 or arguments[0] != "--workplace":
        return "usage: cao-stop-hook --workplace SLUG"
    slug = arguments[1]
    if not re.fullmatch(r"[a-z0-9-]{1,64}", slug):
        return "bad workplace"
    terminal = os.environ.get("CAO_TERMINAL_ID", "")
    if not re.fullmatch(r"[0-9a-f]{8}", terminal):
        return "not a CAO terminal"
    data = sys.stdin.buffer.read(MAX_INPUT + 1)
    if len(data) > MAX_INPUT:
        return "input too long"
    turn = json.loads(data)
    if not isinstance(turn, dict):
        return "bad input"
    if turn.get("stop_hook_active"):
        return "already continuing"
    host = _loopback(os.environ.get("CAO_API_HOST") or "127.0.0.1")
    if host is None:
        return "not a loopback host"

    # A new key each time. A key that repeats gets the last answer again, and the same work twice.
    headers = {"Idempotency-Key": "stop-" + os.urandom(16).hex()}
    token = os.environ.get("CAO_AUTH_LOCAL_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    connection = http.client.HTTPConnection(
        host,
        int(os.environ.get("CAO_API_PORT") or "9889"),
        timeout=max(deadline - time.monotonic() - MARGIN_SECONDS, 0.01),
    )
    path = f"/backlog/workplaces/{slug}/wakes/claim?caller_id={terminal}"
    connection.request("POST", path, headers=headers)
    response = connection.getresponse()
    if response.status != 200:
        return f"HTTP {response.status}"
    answer = json.loads(response.read(MAX_ANSWER))
    items, text = answer.get("items"), answer.get("text")
    if not (isinstance(items, list) and items and isinstance(text, str) and text.strip()):
        return "no work"
    decision = {"decision": "block", "reason": (text + ask(text))[:MAX_REASON]}
    sys.stdout.write(json.dumps(decision) + "\n")
    sys.stdout.flush()
    return "handed over"


def _loopback(host: str) -> str | None:
    """The loopback address ``host`` means, or None. No name is looked up: the token goes there."""
    import ipaddress

    if host in ("localhost", "0.0.0.0"):
        # 0.0.0.0 is an address to listen on; CAO's own clients read it as this machine too.
        return "127.0.0.1"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    return host if address.is_loopback else None
