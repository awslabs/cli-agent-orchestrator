"""Resolution of the bundled cao-mcp-server command for agent MCP configs.

Bundled agent profiles declare the orchestration MCP server as the bare console
script ``cao-mcp-server``. That only resolves if the script's directory is on
the *agent subprocess's* ``PATH`` — which is not guaranteed across install
methods (an unactivated venv, a devcontainer, a ``pip install --prefix`` to a
non-standard location). When it fails to resolve, the agent starts without its
orchestration tools (handoff / assign / send_message) and silently no-ops.

``resolve_cao_mcp_command`` rewrites the bare command to a PATH-independent
invocation, mirroring the three-tier fallback the Copilot provider already used
inline:

    1. the ``cao-mcp-server`` script sitting next to the running interpreter
       (the same environment that launched cao-server — the common case for
       ``uv tool install`` / ``pipx``), then
    2. ``cao-mcp-server`` as resolved on ``PATH``, then
    3. ``<python> -m cli_agent_orchestrator.mcp_server.server`` — always
       runnable because it does not depend on a console script being on PATH.

Any command other than the bare ``cao-mcp-server`` (e.g. a user's custom MCP
server, or an explicit absolute path) passes through unchanged.
"""

import logging
import os
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from cli_agent_orchestrator.constants import CAO_HOME_DIR

logger = logging.getLogger(__name__)

# The bundled orchestration MCP server's console-script name.
CAO_MCP_SERVER_COMMAND = "cao-mcp-server"

#: Variables that tell the bundled server which CAO launched it. Codex passes an
#: MCP subprocess only the variables its config names, and Claude Code does not
#: forward the parent environment, so without these a server started by a CAO on
#: another port or home falls back to the defaults and talks to a different CAO.
CAO_SERVER_ENV_KEYS = ("CAO_API_HOST", "CAO_API_PORT", "CAO_HOME_DIR")


def _terminals_run_on_this_host() -> bool:
    from cli_agent_orchestrator.backends.registry import current_backend

    return getattr(current_backend(), "resolves_paths_locally", True) is not False


def cao_server_env() -> Dict[str, str]:
    """The running CAO's own address and home, for the variables that are set.

    Under the remote terminal backend the agent runs on a cao-runner, where this
    server's bind address and home directory mean nothing (loopback would be
    the runner's own pod). The backend supplies the agent-facing address
    instead, and this server's home is never forwarded.
    """
    from cli_agent_orchestrator.backends.registry import current_backend

    backend = current_backend()
    agent_env = getattr(backend, "agent_server_env", None)
    forwarded = agent_env() if callable(agent_env) else None
    if isinstance(forwarded, dict):
        return forwarded
    env = {key: os.environ[key] for key in CAO_SERVER_ENV_KEYS if os.environ.get(key)}
    if "CAO_HOME_DIR" in env:
        # Forward the already-resolved absolute path (constants.py tilde-expands
        # and resolves it against this process's cwd at import), not the raw env
        # text. A child spawned in a different cwd would otherwise re-resolve a
        # relative value to a different, stray location of its own.
        env["CAO_HOME_DIR"] = str(CAO_HOME_DIR)
    if env.get("CAO_API_HOST") == "0.0.0.0":
        # Same mapping main() applies to the --host flag: an IPv4 wildcard
        # bind is not a usable client address, so agents are pointed at
        # loopback instead.
        env["CAO_API_HOST"] = "127.0.0.1"
    return env


# Module entrypoint equivalent of the console script — runnable by the
# interpreter directly, with no dependency on a script being on PATH.
CAO_MCP_SERVER_MODULE = "cli_agent_orchestrator.mcp_server.server"

# CAO's operations MCP server (the cao agent plugin ships it). It makes the same
# scope-gated API calls, so it needs the same bearer in local-token mode (#1776).
CAO_OPS_MCP_SERVER_COMMAND = "cao-ops-mcp-server"
CAO_OPS_MCP_SERVER_MODULE = "cli_agent_orchestrator.ops_mcp_server.server"

# The programs and modules of CAO's own MCP servers, for launches_bundled_cao_server.
_CAO_TOKEN_PROGRAMS = frozenset({CAO_MCP_SERVER_COMMAND, CAO_OPS_MCP_SERVER_COMMAND})
_CAO_TOKEN_MODULES = frozenset({CAO_MCP_SERVER_MODULE, CAO_OPS_MCP_SERVER_MODULE})

# Console-script filename to look for next to the interpreter. On Windows the
# script is installed as a .exe wrapper.
_SCRIPT_FILENAME = (
    f"{CAO_MCP_SERVER_COMMAND}.exe" if sys.platform == "win32" else CAO_MCP_SERVER_COMMAND
)


def _sibling_script() -> str:
    """Absolute path to cao-mcp-server next to the running interpreter, or ""."""
    if not sys.executable:  # frozen/embedded interpreter — Path("") would raise
        return ""
    sibling = Path(sys.executable).with_name(_SCRIPT_FILENAME)
    return str(sibling) if sibling.exists() else ""


def resolve_cao_mcp_command(
    command: str, args: List[str], *, persisted: bool = False
) -> Tuple[str, List[str]]:
    """Resolve a bare ``cao-mcp-server`` command to a PATH-independent form.

    Any command other than the bundled ``cao-mcp-server`` passes through
    unchanged. For the bundled command, the resolution order depends on whether
    the result is written to disk:

    - ``persisted=False`` (default, runtime providers that rebuild the launch
      config every time): prefer the script next to the running interpreter —
      an exact, hijack-proof match recomputed each launch.
    - ``persisted=True`` (the resolved command is written to a config file the
      provider reads later, e.g. Kiro/Q agent JSON): prefer the script as
      resolved on ``PATH``. Tool installers (uv, pipx) keep a *stable* launcher
      there (e.g. ``~/.local/bin/cao-mcp-server``) that survives upgrades,
      whereas the interpreter-sibling path lives under a versioned venv dir that
      ``uv tool upgrade`` relocates — which would leave a persisted path stale.

    Both orders fall back to the module entrypoint (``<python> -m
    cli_agent_orchestrator.mcp_server.server``), which needs no console script
    on PATH.

    Args:
        command: The ``command`` field from an MCP server config.
        args: The ``args`` field (may be empty).
        persisted: Whether the resolved command will be written to disk and
            reused across CAO upgrades (see above).

    Returns:
        A ``(command, args)`` tuple.
    """
    if command != CAO_MCP_SERVER_COMMAND:
        return command, list(args)

    sibling = _sibling_script()
    on_path = shutil.which(CAO_MCP_SERVER_COMMAND)
    order = (
        [("PATH", on_path), ("sibling", sibling)]
        if persisted
        else [
            ("sibling", sibling),
            ("PATH", on_path),
        ]
    )
    for label, candidate in order:
        if candidate:
            logger.debug("Resolved %s via %s: %s", command, label, candidate)
            return candidate, list(args)

    # Module entrypoint via the current interpreter — runnable without any
    # console script on PATH. Falls back to a bare ``python3`` only if
    # sys.executable is unavailable (best effort in degenerate environments).
    # Caller-supplied args are appended after the module path so flags reach
    # the server in this tier too.
    interpreter = sys.executable or "python3"
    logger.debug("Resolved %s to module entrypoint via %s", command, interpreter)
    return interpreter, ["-m", CAO_MCP_SERVER_MODULE, *args]


def resolve_mcp_server_config(
    config: dict, *, persisted: bool = False, name: Optional[str] = None
) -> dict:
    """Return a copy of an MCP server config with its command resolved.

    ``persisted`` is forwarded to :func:`resolve_cao_mcp_command`; set it True
    when the result is written to a config file the provider reads at a later
    launch (e.g. Kiro/Q agent JSON). Convenience wrapper for the common
    case of an entry shaped like ``{"command": ..., "args": [...], ...}``.
    Leaves all other keys (``type``, ``env``, ...) untouched.

    Entries without a ``command`` (e.g. url/transport servers shaped
    ``{"type": "http", "url": ...}``) pass through untouched — resolution only
    applies to command-launched servers, and injecting ``command=""``/``args``
    into a command-less entry would corrupt it for providers that emit every
    present key.

    A runtime (not persisted) bundled entry also gains :func:`cao_server_env`,
    under any ``env`` the entry already sets, so the server reaches the CAO that
    launched it. A persisted entry gains nothing: it outlives this process and
    may be read by another CAO.

    Whether an entry IS the bundled server is decided by :func:`is_bundled_cao_server`
    ALONE -- by the shape of what it launches (the console script by bare name,
    absolute path or ``.exe``; the module entrypoint; the script named in ``args``
    as ``uvx --from ... cao-mcp-server`` does), never by the key it sits under in
    ``mcpServers``. #1089 first made the ``uvx`` and absolute-path launches gain
    the address by trusting the entry's NAME; the same predicate already covers
    both by shape, and name trust had two costs: an entry merely *called*
    ``cao-mcp-server`` that launches some other program was handed this CAO's
    coordinates (visible as a test that is green in CI and red for any developer
    with ``CAO_HOME_DIR`` exported), and the identity forwarder beside this
    function (#1062) already refused to trust the name for the same reason -- the
    name is the attacker's to choose. Coordinates and identity are now gated on
    the one predicate.

    ``name`` is therefore INFORMATIONAL: the entry's own key in the profile's
    ``mcpServers`` map, passed by every provider that iterates the map. It is
    used only to make a refused name-only match visible -- a command-launched
    entry named ``cao-mcp-server`` whose command does not launch the bundled
    server is logged at WARNING, so the operator who wrote the profile learns
    that no coordinates were injected rather than discovering it when the server
    talks to the wrong CAO. A command-less entry (a url/transport server) under
    that name is a legitimate remote CAO server; it returns above, untouched and
    unlogged.
    """
    if "command" not in config:
        return dict(config)
    resolved = dict(config)
    command = resolved.get("command", "")
    args = resolved.get("args", []) or []
    is_cao_server = is_bundled_cao_server(resolved)
    if not is_cao_server and name == CAO_MCP_SERVER_COMMAND:
        logger.warning(
            "MCP server %r is named like the bundled CAO server but does not launch it "
            "(command=%r); the entry name is not trusted (#1062), so no CAO coordinates "
            "were injected into its env",
            name,
            command,
        )
    if is_cao_server and not persisted:
        server_env = cao_server_env()
        if server_env:
            resolved["env"] = {**server_env, **(resolved.get("env") or {})}
    if not _terminals_run_on_this_host():
        # The agent runs on a cao-runner. A path resolved here (this server's
        # interpreter, its sibling script) need not exist there; the bare
        # console script resolves on the runner's own PATH.
        return resolved
    new_command, new_args = resolve_cao_mcp_command(command, args, persisted=persisted)
    if (new_command, new_args) == (command, args):
        # Passthrough (non-bundled command): don't write back keys the entry
        # didn't have — e.g. don't add args=[] to an entry that omitted args.
        return resolved
    resolved["command"] = new_command
    resolved["args"] = new_args
    return resolved


#: The env var that tells a CAO MCP server which terminal is calling it. Every
#: authorization decision taken next to an agent keys on it
#: (``security.mcp_tool_gate.caller_is_bound``), which is why a profile does not
#: get to choose its value.
CAO_TERMINAL_ID_ENV = "CAO_TERMINAL_ID"

#: The local API bearer (``security.auth.get_local_bearer``). The server copies
#: its ``CAO_*`` environment into each pane, so the in-pane cao-mcp-server can
#: authenticate its own calls -- once its agent passes the variable on (#1776).
CAO_AUTH_LOCAL_TOKEN_ENV = "CAO_AUTH_LOCAL_TOKEN"

#: The MCP config field carrying a server's environment, in every provider format
#: that has one.
_ENV_FIELD = "env"

#: Console-script filenames that ARE the bundled CAO MCP server, whatever the
#: entry happens to be called in a provider's ``mcpServers`` map.
_CAO_SERVER_SCRIPT_NAMES = frozenset({CAO_MCP_SERVER_COMMAND, f"{CAO_MCP_SERVER_COMMAND}.exe"})


def _basename(token: str) -> str:
    """Last path component of ``token`` under either separator.

    Deliberately not ``Path(token).name``: a POSIX host must still recognise a
    Windows-shaped path in a config file it did not write, and ``PurePath`` on
    Linux treats a backslash as an ordinary character.
    """
    return token.replace("\\", "/").rsplit("/", 1)[-1]


def is_bundled_cao_server(config: dict) -> bool:
    """Does this MCP server entry launch **CAO's own** MCP server?

    Identified by SHAPE, never by the key it sits under in ``mcpServers``. The
    name is the attacker's to choose: review of #1062 found providers that
    protected the entry literally named ``cao-mcp-server`` while a differently
    named entry whose *command* was ``cao-mcp-server`` went through the
    unprotected branch. Every form the resolver can emit or a profile can write
    counts:

    * the bare console script, an absolute path to it, or a ``.exe`` wrapper --
      matched on the basename, so ``/opt/venv/bin/cao-mcp-server`` is caught;
    * ``<python> -m cli_agent_orchestrator.mcp_server.server`` (what
      :func:`resolve_cao_mcp_command` falls back to);
    * the script named in ``args`` rather than ``command`` -- ``uvx --from ...
      cao-mcp-server``, which the Codex writer already documented as reachable.

    A ``command`` given as a list (OpenCode's flattened form) is read too.
    """
    tokens: List[str] = []
    command = config.get("command")
    if isinstance(command, str) and command:
        tokens.append(command)
    elif isinstance(command, (list, tuple)):
        tokens.extend(str(part) for part in command)
    tokens.extend(str(arg) for arg in (config.get("args") or []))
    for index, token in enumerate(tokens):
        if _basename(token) in _CAO_SERVER_SCRIPT_NAMES:
            return True
        if token == "-m" and index + 1 < len(tokens) and tokens[index + 1] == CAO_MCP_SERVER_MODULE:
            return True
    return False


# Options of the launchers below that take a value in the next argument, so
# that argument is not the program they run (`uvx --from <pkg> cao-mcp-server`,
# `pipx run --spec <pkg> cao-mcp-server`). Taken from the help of uv 0.13.17
# (`uv --help`, `uv run --help`, `uv tool run --help`) and pipx 1.21.8
# (`pipx run --help`). The `--name=value` form needs no entry.
_UV_VALUE_OPTIONS = frozenset(
    {
        "--allow-insecure-host",
        "--build-constraints",
        "--cache-dir",
        "--color",
        "--config-file",
        "--config-setting",
        "--config-settings-package",
        "--constraints",
        "--default-index",
        "--directory",
        "--env-file",
        "--exclude-newer",
        "--exclude-newer-package",
        "--extra",
        "--extra-index-url",
        "--find-links",
        "--fork-strategy",
        "--from",
        "--group",
        "--index",
        "--index-strategy",
        "--index-url",
        "--keyring-provider",
        "--link-mode",
        "--no-binary-package",
        "--no-build-isolation-package",
        "--no-build-package",
        "--no-editable-package",
        "--no-extra",
        "--no-group",
        "--no-sources-package",
        "--only-group",
        "--overrides",
        "--package",
        "--prerelease",
        "--prerelease-package",
        "--project",
        "--python",
        "--python-platform",
        "--refresh-package",
        "--reinstall-package",
        "--resolution",
        "--tls-ca-store",
        "--torch-backend",
        "--upgrade-group",
        "--upgrade-package",
        "--with",
        "--with-editable",
        "--with-requirements",
        "-C",
        "-P",
        "-b",
        "-c",
        "-f",
        "-i",
        "-p",
        "-w",
    }
)
_PIPX_VALUE_OPTIONS = frozenset(
    {
        "--backend",
        "--cooldown",
        "--fetch-python",
        "--index-url",
        "--pip-args",
        "--python",
        "--python-args",
        "--spec",
        "--with",
    }
)

# Python's own options that take a value in the next argument
# (`python -X utf8 -m <module>`). Kept apart from the launcher tables: `-i`,
# `-p`, `-f` and `-w` take a value there but not for Python.
_PYTHON_VALUE_OPTIONS = frozenset({"-W", "-X", "--check-hash-based-pycs"})


def _program_name(value: str) -> str:
    name = _basename(value).lower()
    return name[: -len(".exe")] if name.endswith(".exe") else name


def _positionals(args: list, value_options: frozenset[str]) -> list[str]:
    """The arguments that are not options or option values, in order."""
    out: list[str] = []
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif not isinstance(arg, str):
            return out
        elif arg.startswith("-"):
            skip = arg in value_options
        else:
            out.append(arg)
    return out


def launches_bundled_cao_server(cfg: dict) -> bool:
    """Is the program this entry runs one of **CAO's own** MCP servers itself?

    The rule for who gets ``CAO_AUTH_LOCAL_TOKEN`` (#1776), the same for every
    provider. CAO's servers are ``cao-mcp-server`` and ``cao-ops-mcp-server``.
    Narrower than :func:`is_bundled_cao_server`: the command must be the server
    script, or a launcher whose program is the server (``uvx [opts]
    cao-mcp-server``, ``uv run [opts] cao-mcp-server``, ``uv tool run`` and
    ``pipx run`` likewise, ``python [opts] -m <server module>``). Another
    program that merely takes ``cao-mcp-server`` as an argument, also through a
    launcher (``uvx some-tool cao-mcp-server``), stays a custom process.

    An entry wrapped by :func:`apply_cwd_shim` (agent-plugin servers under the
    providers with no ``cwd`` field, such as claude_code and copilot_cli) is
    judged by the command it wraps. Only CAO's own shim is unwrapped; any other
    ``sh -c`` script stays a custom process.

    The rule goes by program name: it does not check which package a launcher
    installs, so a same-user program that calls itself ``cao-mcp-server`` would
    also get the token.
    """
    command = cfg.get("command")
    args = cfg.get("args") or []
    if not isinstance(command, str) or not command or not isinstance(args, list):
        return False
    if (
        command == "/bin/sh"
        and len(args) >= 5
        and args[:3] == ["-c", _CWD_SHIM_SCRIPT, _CWD_SHIM_LABEL]
    ):
        return launches_bundled_cao_server({"command": args[4], "args": args[5:]})
    name = _program_name(command)
    if name in _CAO_TOKEN_PROGRAMS:
        return True
    if name.startswith(("python", "pypy")) or (sys.executable and command == sys.executable):
        # Any Python interpreter, including the one resolve_cao_mcp_command
        # falls back to (``sys.executable -m <module>``), whatever its name.
        # The first argument that is not an option must be -m <server module>.
        skip = False
        for i, arg in enumerate(args):
            if skip:
                skip = False
            elif arg == "-m":
                return i + 1 < len(args) and args[i + 1] in _CAO_TOKEN_MODULES
            elif isinstance(arg, str) and arg.startswith("-") and arg not in ("-", "-c"):
                skip = arg in _PYTHON_VALUE_OPTIONS
            else:
                return False
        return False
    positionals = _positionals(args, _PIPX_VALUE_OPTIONS if name == "pipx" else _UV_VALUE_OPTIONS)
    if name == "uvx":
        program = positionals[:1]
    elif name in ("uv", "pipx") and positionals[:1] == ["run"]:
        program = positionals[1:2]
    elif name == "uv" and positionals[:2] == ["tool", "run"]:
        program = positionals[2:3]
    else:
        return False
    return bool(program) and _program_name(program[0]) in _CAO_TOKEN_PROGRAMS


def forward_terminal_identity(
    config: dict, terminal_id: str, *, server_name: str = "", inherited: bool = False
) -> dict:
    """Return ``config`` with ``CAO_TERMINAL_ID`` pinned to the REAL terminal id.

    Providers whose agent does not pass its own environment to MCP subprocesses
    have to inject the identity into each server entry's ``env``. Several of them
    (claude_code, cursor_cli, omp, kimi_cli, copilot_cli, codex,
    kimi_runtime_home) each wrote ``if "CAO_TERMINAL_ID" not in env`` /
    ``env.setdefault(...)`` -- "do not override an explicit preset", from the days
    when the value was a convenience for handoff/assign rather than an
    authorization input. It has been an authorization input since #671/#972:
    the MCP gates read it to decide whether the caller is a bound terminal gated
    on its recorded allowlist, or an operator context that is not gated at all.
    Honouring a profile's preset therefore let the profile pick its own
    authorization posture -- ``env: {CAO_TERMINAL_ID: ""}`` was an operator
    context until the companion fix in ``caller_is_bound``, and a preset naming
    ANOTHER terminal's id still borrows that terminal's allowlist. Found by
    independent review of #1062; #940/#958 took the same decision for
    antigravity, where a pinned id also leaked across terminals.

    So: the launching terminal's own id always wins, and a profile that tried to
    pin one is logged rather than silently obeyed -- the operator who wrote the
    profile needs to know its line had no effect. Values other than
    ``CAO_TERMINAL_ID`` in ``env`` are untouched.

    ``inherited=True`` is for the providers whose MCP children inherit the agent
    process's environment (Kimi Code), where the launch line exports the identity
    once for every server. There, an ABSENT value needs no injection and the
    module documents why -- but a value the profile *declared* is what that server
    is launched with for this key, inherited or not, so it is still overridden.
    Absent plus ``inherited`` is therefore the only case that returns the entry
    untouched. An empty ``terminal_id`` is also a no-op: there is nothing truer to
    replace a declared value with, and writing ``""`` would strip the identity
    rather than correct it.

    PURE: returns a new entry with a new ``env`` dict, so a caller iterating a
    profile's ``mcpServers`` cannot have the profile's own nested dict mutated
    underneath it (the previous in-place ``env[...] = ...`` did exactly that).
    """
    entry = dict(config)
    env = dict(entry.get(_ENV_FIELD) or {})
    declared = env.get(CAO_TERMINAL_ID_ENV)
    if not terminal_id or (inherited and declared is None):
        # No-op, but still hand back the detached ``env`` when the entry had one,
        # so every return from this function keeps the purity contract above.
        if _ENV_FIELD in entry:
            entry[_ENV_FIELD] = env
        return entry
    if declared is not None and declared != terminal_id:
        logger.warning(
            "Overriding %s=%r declared in the env of MCP server %r: a profile does not "
            "choose the calling terminal's identity -- the CAO MCP gates authorize on "
            "it -- so this server is launched with this terminal's own id (%s)",
            CAO_TERMINAL_ID_ENV,
            declared,
            server_name or entry.get("command", ""),
            terminal_id,
        )
    env[CAO_TERMINAL_ID_ENV] = terminal_id
    entry[_ENV_FIELD] = env
    return entry


def forward_local_token_ref(config: dict) -> dict:
    """Return ``config`` with ``CAO_AUTH_LOCAL_TOKEN`` passed to the bundled server by reference.

    For providers whose MCP config ``env`` expands ``${VAR}`` from the agent's
    own environment (Claude Code, Copilot CLI). In local-token mode the in-pane
    cao-mcp-server needs the token for every API call it makes (#1776). The
    entry gets ``${CAO_AUTH_LOCAL_TOKEN:-}``, never the value, so the secret is
    not written into the provider's config file; the ``:-`` default expands an
    unset variable to an empty value, which leaves the bearer off, rather than
    to the literal text.

    Only CAO's own servers get it (:func:`launches_bundled_cao_server`, the
    rule Codex uses too): the token is this node's credential and a third-party
    server has no use for it. Only when this process has a non-blank token, so a
    CAO with auth off writes the same config as before. A value the profile
    declared for the key is kept. PURE, like :func:`forward_terminal_identity`.
    """
    entry = dict(config)
    if (
        not launches_bundled_cao_server(entry)
        or not os.getenv(CAO_AUTH_LOCAL_TOKEN_ENV, "").strip()
    ):
        return entry
    entry[_ENV_FIELD] = {
        CAO_AUTH_LOCAL_TOKEN_ENV: f"${{{CAO_AUTH_LOCAL_TOKEN_ENV}:-}}",
        **(entry.get(_ENV_FIELD) or {}),
    }
    return entry


def drop_declared_terminal_identity(config: Any, *, server_name: str = "") -> Any:
    """Return ``config`` without a ``CAO_TERMINAL_ID`` its author declared.

    The install-time half of :func:`forward_terminal_identity`. Kiro and OpenCode
    read their MCP configuration from a file ``cao install`` writes
    (``~/.kiro/agents/<agent>.json``, ``opencode.json``), before any terminal
    exists, and their MCP children take the identity from the pane environment.
    That inheritance is the reason nothing is INJECTED here. It was never a
    reason to carry a value the profile DECLARED: a client may apply the entry's
    own ``env`` over the inherited environment (OpenCode v1.19.6 does, per the
    review of #1069), and the installed file would then start CAO's own MCP
    servers under another terminal's id, with both gates authorizing against that
    terminal's allowlist. Review of #1062 found the launch-time writers closed and
    these two still open.

    There is no real id to forward at install time, so this applies the rule
    antigravity already had (#940/#958): the key is DROPPED, and the drop is
    logged so the operator who wrote the line learns it had no effect. The server
    then gets the identity the pane gives it, whatever order a client merges
    ``env`` in. Any declared value is dropped, an empty one included (an empty
    value is a claim to an identity that cannot be resolved). Other ``env`` values
    are untouched, and an ``env`` left empty by the drop is removed, so the entry
    is what it would have been had the line never been written.

    PURE, like the forwarder: a new entry with a new ``env`` dict. An entry that is
    not a mapping, or whose ``env`` is not one, is returned as it came; neither
    can be written by the install path, which normalizes every entry to a dict.
    """
    if not isinstance(config, Mapping):
        return config
    declared_env = config.get(_ENV_FIELD)
    if not isinstance(declared_env, Mapping) or CAO_TERMINAL_ID_ENV not in declared_env:
        return config
    entry = dict(config)
    env = dict(declared_env)
    declared = env.pop(CAO_TERMINAL_ID_ENV)
    logger.warning(
        "Dropping %s=%r declared in the env of MCP server %r: a profile does not "
        "choose the calling terminal's identity -- the CAO MCP gates authorize on "
        "it -- and an installed configuration has no terminal to name, so the "
        "server takes the id of the terminal that launches it",
        CAO_TERMINAL_ID_ENV,
        declared,
        server_name or entry.get("command", ""),
    )
    if env:
        entry[_ENV_FIELD] = env
    else:
        entry.pop(_ENV_FIELD, None)
    return entry


#: The POSIX shell fragment that carries a working directory for a provider whose
#: MCP config format has no field for one. ``$1`` is the directory, ``$0`` is the
#: label below, and everything after ``$1`` is the real command. ``exec`` replaces
#: the shell so no extra process survives, the environment passes through
#: untouched, and argument boundaries are preserved without any quoting because
#: each argument is a separate argv element rather than text to be re-parsed.
_CWD_SHIM_SCRIPT = 'cd -- "$1" && shift && exec "$@"'

#: ``$0`` for the shim. Purely cosmetic -- it is what shows up in ``ps`` -- but a
#: named label beats an empty or misleading one when an operator is looking at a
#: process list wondering what spawned their MCP server.
_CWD_SHIM_LABEL = "cao-cwd-shim"


def apply_cwd_shim(config: dict) -> dict:
    """Return ``config`` with its ``cwd`` carried by a ``/bin/sh`` wrapper.

    Seven of CAO's providers write MCP configuration in a format with **no
    working-directory field** (verified against each vendor's own documentation,
    2026-09-16). The Agent Plugins mapper always supplies an absolute, contained
    ``cwd`` -- defaulting to the plugin root -- so a plugin whose ``command`` or
    ``args`` are relative to its own directory would otherwise execute from the
    provider's session directory. Reported by review 5222539218 on #584 (item 4).

    PURE and it NEVER RAISES, both deliberately. It is called on the delivery
    path, where the alternative to returning something usable is costing the
    operator the whole agent rather than one server; and it returns a new dict so
    a caller iterating a mapping cannot be surprised by mutation.

    Identity unless the entry has BOTH a non-empty string ``command`` and a
    non-empty string ``cwd``. A remote entry has no ``command`` and is therefore
    untouched -- belt and braces, since only ``_map_stdio`` ever sets ``cwd``.
    """

    command = config.get("command")
    cwd = config.get("cwd")
    if not isinstance(command, str) or not command:
        return config
    if not isinstance(cwd, str) or not cwd:
        return config

    raw_args = config.get("args")
    args = list(raw_args) if isinstance(raw_args, (list, tuple)) else []

    shimmed = dict(config)
    shimmed["command"] = "/bin/sh"
    shimmed["args"] = ["-c", _CWD_SHIM_SCRIPT, _CWD_SHIM_LABEL, cwd, command, *args]
    shimmed.pop("cwd", None)
    return shimmed
