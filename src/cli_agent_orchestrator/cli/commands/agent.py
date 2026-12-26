"""Agent orchestration commands for the CLI Agent Orchestrator CLI (issue #616).

CLI equivalents of the in-session MCP orchestration tools -- ``assign``,
``handoff``, ``send_message``, and ``delete_terminal`` -- plus ``status``/
``result`` for checking on a worker. Motivating case: an agent's
``cao-mcp-server`` child process has died (or was never wired up) but the
terminal's own shell is still healthy -- these commands are the escape hatch
back to orchestration without a live MCP connection.

Every subcommand is a thin wrapper around ``utils.orchestration`` -- the SAME
module the MCP tools in ``mcp_server/server.py`` call -- so behavior can never
drift between "orchestrate via MCP" and "orchestrate via this CLI". The
caller's own terminal is inferred from ``CAO_TERMINAL_ID`` (see
``_current_terminal_id`` in that module, invoked internally by assign/handoff/
send-message exactly as the MCP tools already do), never a CLI flag.
"""

import json as _json
import sys
import threading

import click

from cli_agent_orchestrator.utils.orchestration import (
    _assign_impl,
    _cancel_impl,
    _handoff_impl_sync,
    _result_impl,
    _send_message_impl,
    _status_impl,
)

# Heartbeat cadence (seconds) for `cao agent handoff`'s progress ticker. The
# handoff is ONE blocking call to cao-server with no run id to poll, so the
# ticker can only report elapsed time, not real progress.
_HANDOFF_HEARTBEAT_INTERVAL_S = 30


def _machine_mode(as_json: bool) -> bool:
    """Whether output should be a single stable JSON object.

    Mirrors ``cli/commands/workflow.py``'s ``_machine_mode``: on when --json
    is set OR stdout is not a TTY, so a piped/CI invocation gets a parseable
    result instead of a human progress stream.
    """
    return bool(as_json) or not sys.stdout.isatty()


def _emit(result: dict, as_json: bool) -> bool:
    """Render an impl-function result dict (human or --json) and return its success flag.

    Deliberately generic: assign/send-message/status/result/cancel each
    return a differently-shaped dict -- no MCP tool ever standardized one
    envelope across all of them -- so this renders whatever keys are present
    rather than hard-coding per-command fields. ``output`` (a worker's full
    response text) gets its own multi-line block; every other key is one
    ``key: value`` line. ``success`` itself is never printed as a line -- the
    command's exit code already carries it.
    """
    if as_json:
        click.echo(_json.dumps(result, indent=2))
        return bool(result.get("success"))
    for key, value in result.items():
        if key == "success" or value is None:
            continue
        if key == "output":
            click.echo("output:")
            click.echo(value)
        else:
            click.echo(f"{key}: {value}")
    return bool(result.get("success"))


def _resolve_message(message, message_file):
    """Return the task text from the MESSAGE argument or ``--message-file``, never both.

    One shared helper so assign/handoff/send-message cannot drift on how a
    message is read (issue #616 asked for file/stdin input on all three).
    ``--message-file`` is a ``click.File`` opened as UTF-8, so ``-`` is stdin
    and an unreadable path is already a usage error before this runs. Exactly
    ONE trailing newline is dropped -- every editor and ``echo`` leaves one,
    and the MCP tools never saw it -- while a deliberately blank last line
    (two newlines) survives. A message that is empty after that is refused,
    since a worker handed a blank task has nothing to do.
    """
    if message is not None and message_file is not None:
        raise click.UsageError("MESSAGE and --message-file are mutually exclusive; give one.")
    if message is None and message_file is None:
        raise click.UsageError(
            "Missing message: give MESSAGE or --message-file PATH ('-' for stdin)."
        )
    if message_file is None:
        return message
    text = message_file.read()
    if text.endswith("\n"):
        text = text[:-1]
    if not text.strip():
        raise click.UsageError(f"--message-file '{message_file.name}' is empty.")
    return text


# The same option on every command that takes a free-text message; declared once
# so the three cannot diverge in type, encoding or help text.
_message_file_option = click.option(
    "--message-file",
    "message_file",
    type=click.File("r", encoding="utf-8"),
    default=None,
    help=(
        "Read the message from this UTF-8 file instead of MESSAGE ('-' reads stdin). "
        "One trailing newline is dropped. Mutually exclusive with MESSAGE."
    ),
)


@click.group()
def agent():
    """Orchestrate other agents from the shell.

    CLI equivalents of the cao-mcp-server orchestration tools (assign,
    handoff, send_message, delete_terminal) plus status/result for checking
    on a worker -- for use when a terminal's MCP connection is unavailable.
    The caller's own terminal is inferred from the CAO_TERMINAL_ID
    environment variable, exactly like the MCP tools. `handoff` also works
    outside a CAO terminal; `assign` must run inside one.

    Requires a running cao-server.

    \b
    Examples:
      cao agent handoff developer "Add a unit test for parse_args" --timeout 900
      cao agent handoff developer "Run the test suite" --no-wait
      cao agent handoff reviewer --message-file task.md --json
      git diff | cao agent send-message --message-file - --to c0ffee01
    """


@agent.command(name="assign")
@click.argument("agent_profile")
@click.argument("message", required=False, default=None)
@_message_file_option
@click.option(
    "--working-directory",
    default=None,
    help="Working directory for the worker (defaults to the caller's cwd).",
)
@click.option(
    "--engine",
    default=None,
    help="Explicit Kiro engine for the worker (v2 or v3; kas is an alias of v3).",
)
@click.option(
    "--model", default=None, help="Model override for the worker (not honored by every provider)."
)
@click.option(
    "--use-worktree",
    is_flag=True,
    default=False,
    help="Give the worker its own git worktree instead of sharing the caller's checkout.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit the result as JSON.")
@click.option(
    "--description",
    default=None,
    help="Optional description of the worker responsibility (64 Unicode code points; truncated on creation).",
)
def assign_cmd(
    agent_profile,
    message,
    message_file,
    working_directory,
    engine,
    model,
    use_worktree,
    as_json,
    description,
):
    """Assign a task to a new worker terminal without blocking.

    Equivalent to the MCP `assign` tool. Must run from inside a CAO terminal
    (CAO_TERMINAL_ID set) so the worker joins the caller's session and its
    results can route back -- the sender's terminal id and callback
    instructions are appended to MESSAGE automatically, same as the MCP tool.
    The worker can reply with `cao agent send-message` (omit --to to route
    back to this terminal), or you can poll it with `cao agent status` /
    `cao agent result`. Clean it up with `cao agent cancel --delete
    TERMINAL_ID` once you no longer need it.

    The task is MESSAGE, or the contents of --message-file PATH ('-' for
    stdin) for anything longer than a shell argument comfortably holds.

    Requires a running cao-server.
    """
    message = _resolve_message(message, message_file)
    result = _assign_impl(
        agent_profile,
        message,
        working_directory,
        engine=engine,
        model=model,
        use_worktree=use_worktree,
        description=description,
    )
    if not _emit(result, as_json):
        raise click.exceptions.Exit(1)


@agent.command(name="handoff")
@click.argument("agent_profile")
@click.argument("message", required=False, default=None)
@_message_file_option
@click.option(
    "--timeout",
    type=click.IntRange(1, 3600),
    default=600,
    show_default=True,
    help="Maximum seconds to wait for the worker to complete.",
)
@click.option(
    "--working-directory",
    default=None,
    help="Working directory for the worker (defaults to the caller's cwd).",
)
@click.option(
    "--engine",
    default=None,
    help="Explicit Kiro engine for the worker (v2 or v3; kas is an alias of v3).",
)
@click.option(
    "--model", default=None, help="Model override for the worker (not honored by every provider)."
)
@click.option(
    "--use-worktree",
    is_flag=True,
    default=False,
    help="Give the worker its own git worktree instead of sharing the caller's checkout.",
)
@click.option(
    "--no-wait",
    "no_wait",
    is_flag=True,
    default=False,
    help="Return once the worker exists; don't wait for it.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit the result as JSON.")
@click.option(
    "--description",
    default=None,
    help="Optional description of the worker responsibility (64 Unicode code points; truncated on creation).",
)
def handoff_cmd(
    agent_profile,
    message,
    message_file,
    timeout,
    working_directory,
    engine,
    model,
    use_worktree,
    no_wait,
    as_json,
    description,
):
    """Hand off a task to a worker and wait for it.

    Creates an AGENT_PROFILE worker, sends it MESSAGE (or the contents of
    --message-file PATH, '-' for stdin), prints its output, and deletes the
    worker on success. Works outside a CAO terminal, but run it inside one so
    the worker inherits that terminal's session and tool restrictions.

    The worker's terminal_id is printed to stderr as soon as it exists.
    --no-wait returns once MESSAGE is sent and leaves the worker running;
    follow up with `cao agent status`, `cao agent result`, and
    `cao agent cancel --delete`. Re-running after an interrupt starts a new
    worker; it does not resume the old one.

    Requires a running cao-server.

    \b
    Exit codes:
      0    completed (or created, with --no-wait)
      1    failed, errored, or timed out
      130  interrupted; the worker may still be running
    """
    message = _resolve_message(message, message_file)
    machine = _machine_mode(as_json)
    if not machine and not no_wait:
        click.echo(f"Waiting for '{agent_profile}' to complete (timeout {timeout}s)...")

    def _report_terminal_id(terminal_id: str) -> None:
        click.echo(f"terminal_id: {terminal_id}", err=True)

    stop_heartbeat = threading.Event()

    def _heartbeat() -> None:
        elapsed = 0
        while not stop_heartbeat.wait(_HANDOFF_HEARTBEAT_INTERVAL_S):
            elapsed += _HANDOFF_HEARTBEAT_INTERVAL_S
            click.echo(f"  ... still waiting ({elapsed}s elapsed)", err=True)

    heartbeat_thread = None
    if not machine and not no_wait:
        heartbeat_thread = threading.Thread(target=_heartbeat, daemon=True)
        heartbeat_thread.start()

    try:
        # Direct sync call, no thread hop: this process has no event loop to
        # keep free, and running the body on the main thread is what lets
        # Ctrl-C interrupt the run-step POST (issue #1898 review). The MCP
        # handoff tool runs ``_handoff_impl_sync`` on the ``cao-mcp-long``
        # pool instead.
        result = _handoff_impl_sync(
            agent_profile,
            message,
            timeout,
            working_directory,
            engine=engine,
            model=model,
            use_worktree=use_worktree,
            description=description,
            on_terminal_id=_report_terminal_id,
            wait=not no_wait,
        )
    except KeyboardInterrupt:
        click.echo(
            "\nInterrupted -- the handoff request may still be running on cao-server. "
            "If a terminal_id was printed above, check it with `cao agent status`; "
            "otherwise check `cao session list` to find and clean up an orphaned worker.",
            err=True,
        )
        sys.exit(130)
    finally:
        stop_heartbeat.set()
        if heartbeat_thread is not None:
            heartbeat_thread.join(timeout=1.0)

    if not _emit(result.model_dump(), as_json):
        raise click.exceptions.Exit(1)


@agent.command(name="send-message")
@click.argument("message", required=False, default=None)
@_message_file_option
@click.option(
    "--to",
    "receiver_id",
    default=None,
    help=(
        "Target terminal ID. Omit to reply to the terminal that assigned/handed off to "
        "this one (the recorded caller)."
    ),
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit the result as JSON.")
def send_message_cmd(message, message_file, receiver_id, as_json):
    """Send a message to another terminal's inbox.

    Equivalent to the MCP `send_message` tool. Delivered when the destination
    terminal is IDLE. Omit --to to reply to the recorded caller -- the
    terminal that created this one via assign/handoff, resolved from
    CAO_TERMINAL_ID -- the reliable way to send results back to a supervisor.
    The text is MESSAGE, or the contents of --message-file PATH ('-' for
    stdin) -- the natural way to forward a result file or a command's output.

    Requires a running cao-server.
    """
    message = _resolve_message(message, message_file)
    result = _send_message_impl(receiver_id, message)
    if not _emit(result, as_json):
        raise click.exceptions.Exit(1)


@agent.command(name="status")
@click.argument("terminal_id")
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit the result as JSON.")
def status_cmd(terminal_id, as_json):
    """Show a worker terminal's current status.

    The status is one of: unknown, idle, processing, completed,
    waiting_user_answer, error.

    No MCP tool exposes this today -- an assign caller normally learns
    completion from the worker's own send_message callback. This is the
    poll-style check for when that callback hasn't arrived yet (or the
    worker was never told to send one).

    Requires a running cao-server.
    """
    result = _status_impl(terminal_id)
    if not _emit(result, as_json):
        raise click.exceptions.Exit(1)


@agent.command(name="result")
@click.argument("terminal_id")
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit the result as JSON.")
def result_cmd(terminal_id, as_json):
    """Show a worker terminal's last response.

    The tail of its most recent turn -- the CLI counterpart of what a
    supervisor would otherwise learn from a worker's send_message callback.

    Requires a running cao-server.
    """
    result = _result_impl(terminal_id)
    if not _emit(result, as_json):
        raise click.exceptions.Exit(1)


@agent.command(name="cancel")
@click.argument("terminal_id")
@click.option(
    "--delete",
    "delete_flag",
    is_flag=True,
    default=False,
    help=(
        "Free the terminal entirely (same as the delete_terminal MCP tool), "
        "instead of just interrupting its current turn."
    ),
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit the result as JSON.")
def cancel_cmd(terminal_id, delete_flag, as_json):
    """Stop a worker terminal's current turn.

    Default: sends an interrupt (C-c) -- cooperative, the terminal survives
    so it can be reassigned (same spirit as `cao workflow cancel`). --delete
    instead frees the terminal entirely, equivalent to the delete_terminal
    MCP tool -- use it once you are done with a worker (assign's own success
    message points here for cleanup).

    --delete acts immediately; there is no confirmation prompt.

    Requires a running cao-server.
    """
    result = _cancel_impl(terminal_id, delete=delete_flag)
    if not _emit(result, as_json):
        raise click.exceptions.Exit(1)
