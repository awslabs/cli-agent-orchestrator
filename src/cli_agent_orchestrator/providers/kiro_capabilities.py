"""Capability probing and command construction for the Kiro wrapper.

Phase 0 intentionally keeps this module independent from terminal allocation.
The probe uses bounded root help, chat help, and version commands; callers must
complete it before creating a backend session, database row, or provider.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from typing import Callable, Iterable, Mapping, Optional, Sequence

from cli_agent_orchestrator.models.kiro_engine import KiroEngine
from cli_agent_orchestrator.providers.kiro_v3_schema import (
    SUPPORTED_KIRO_CLI_VERSIONS,
    KiroV3ObservedRefusal,
    KiroV3Refusal,
    KiroV3UnsupportedVersionError,
    KiroV3UnverifiedVersionError,
    kiro_v3_schema_for_cli_version,
    observed_kiro_v3_entry,
)
from cli_agent_orchestrator.utils.start_failure import StartFailure, StartReason

ProbeRunner = Callable[..., subprocess.CompletedProcess[str]]

_FLAG_CAPABILITIES = {
    "profile": "--agent",
    "model": "--model",
    "ui": "--legacy-ui",
    "trust": "--trust-all-tools",
    "mcp_startup": "--require-mcp-startup",
    # Requested only when a launch sets an effort (#1074 phase 5).
    "effort": "--effort",
    # Every v3 launch skips the workspace-trust dialog with it (#1167).
    "trust_workspace": "--trust-workspace",
}
_BARE_BOOLEAN_FLAGS = frozenset(
    {
        "--legacy-ui",
        "--trust-all-tools",
        "--require-mcp-startup",
        "--trust-workspace",
    }
)
_VALUE_BEARING_FLAGS = frozenset({"--agent", "--model", "--effort"})
_REQUESTED_FLAGS = frozenset(
    {
        "--agent-engine",
        *_BARE_BOOLEAN_FLAGS,
        *_VALUE_BEARING_FLAGS,
    }
)
_VERSION_RE = re.compile(r"(?:kiro-cli\s+(?:version\s*)?|version\s+)([0-9][^\s]*)", re.I)
_AGENT_ENGINE_TOKEN = r"[A-Za-z0-9][A-Za-z0-9_-]*"
_AGENT_ENGINE_VALUES = rf"{_AGENT_ENGINE_TOKEN}(?:\s*[|,]\s*{_AGENT_ENGINE_TOKEN})*"
_BARE_AGENT_ENGINE_TOKEN = r"v[0-9]+"
_BARE_AGENT_ENGINE_VALUES = rf"{_BARE_AGENT_ENGINE_TOKEN}(?:\s*[|,]\s*{_BARE_AGENT_ENGINE_TOKEN})*"
_OPTION_NAME = r"--[A-Za-z0-9][\w-]*"
_METAVARIABLE = r"(?:<[A-Za-z][A-Za-z0-9_-]*>|\[[A-Za-z][A-Za-z0-9_-]*\]|[A-Z][A-Z0-9_-]*)"
_AGENT_ENGINE_DECLARATION_RE = re.compile(
    rf"""
    ^\s*(?:-[A-Za-z0-9](?:,\s+|\s+))?--agent-engine
    \s+
    (?P<values>
        <{_AGENT_ENGINE_VALUES}>
        |\[{_AGENT_ENGINE_VALUES}\]
        |\{{{_AGENT_ENGINE_VALUES}\}}
        |{_BARE_AGENT_ENGINE_VALUES}
    )
    \s*$
    """,
    re.X,
)
_POSSIBLE_VALUES_RE = re.compile(
    rf"""
    \[?possible\s+values:\s*
    (?P<values>{_AGENT_ENGINE_TOKEN}(?:\s*[|,]\s*{_AGENT_ENGINE_TOKEN})*)
    \]?
    \s*$
    """,
    re.I | re.X,
)
_AGENT_ENGINE_VALUE_DECLARATION_RE = re.compile(
    rf"(?:<{_AGENT_ENGINE_VALUES}>|\[{_AGENT_ENGINE_VALUES}\]|\{{{_AGENT_ENGINE_VALUES}\}}|{_BARE_AGENT_ENGINE_VALUES})"
)
_METAVARIABLE_RE = re.compile(rf"{_METAVARIABLE}")
_OPTION_TOKEN_RE = re.compile(
    rf"(?P<flag>{_OPTION_NAME})(?P<variadic>\.\.\.)?(?:\s+(?P<value>\S+))?"
)
_MALFORMED_AGENT_ENGINE_VALUES_RE = re.compile(
    r"(?:[<\[{][A-Za-z0-9_|, -]*|v[0-9]+(?:\s*[|,]\s*v[0-9]+)*[/]?)$"
)


class KiroCapabilityError(ValueError):
    """A structured, actionable Kiro wrapper capability failure."""

    def __init__(
        self,
        kind: str,
        engine: KiroEngine,
        message: str,
        *,
        capability: Optional[str] = None,
        version: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.engine = engine
        self.capability = capability
        self.version = version

    def start_failure(self) -> StartFailure:
        """Every kind means kiro-cli could not be started: it is missing, its help probe timed
        out or was unusable, or the wrapper lacks a flag the engine needs."""
        return StartFailure(StartReason.PROVIDER_FAILED, provider="kiro_cli")


#: What a missing v3 wrapper flag's refusal suggests by default; an ephemeral
#: helper, which runs only on v3, names its own (#1167 Phase 2).
MISSING_FLAG_REMEDY = "Retry with engine 'v2'."


def missing_flag_message(
    engine: KiroEngine, flag: str, version: Optional[str], remedy: Optional[str]
) -> str:
    """The refusal for a wrapper flag ``engine`` needs that Kiro wrapper help did not list."""
    detail = f" Detected wrapper version: {version}." if version else ""
    retry = f" {remedy}" if remedy else ""
    return (
        f"Kiro engine '{engine.value}' requires wrapper flag {flag!r}, "
        f"but it was not advertised by Kiro wrapper help.{detail}{retry}"
    )


class KiroV3LaunchError(KiroV3Refusal):
    """A Kiro v3 launch refused by one of CAO's own checks (#1167); nothing was typed.

    Also raised on Kiro v2 when startup shows the fullscreen picker.

    ``code`` is provisional: ``kiro_v3_bad_effort``, ``kiro_v3_unrestricted``,
    ``kiro_v3_home_unsupported``, ``kiro_v3_not_installed``,
    ``kiro_v3_agent_unreadable`` and ``kiro_v3_bad_cwd`` refuse before allocation
    (``kiro_v3_bad_cwd`` also at the workspace re-check after the header);
    ``kiro_v3_trust_dialog`` and ``kiro_v3_startup_dialog`` after kiro-cli started,
    with no key sent to the dialog.
    ``kiro_startup_fullscreen_dialog`` is raised on both v2 and v3 when kiro-cli shows the
    "Fullscreen is here" picker at startup, with no key sent.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


@dataclass(frozen=True)
class KiroCapabilities:
    """Wrapper capabilities discovered for one creation attempt."""

    version: Optional[str]
    flags: frozenset[str]
    agent_engines: frozenset[str] = field(default_factory=frozenset)

    def supports(self, flag: str) -> bool:
        return flag in self.flags

    def supports_agent_engine(self, engine: KiroEngine) -> bool:
        """Return whether wrapper help explicitly advertises the requested selector value."""
        return engine.value in self.agent_engines


def _run(
    runner: ProbeRunner,
    command: Sequence[str],
    timeout: float,
    engine: KiroEngine,
    *,
    stdin: Optional[int] = None,
    env: Optional[Mapping[str, str]] = None,
) -> subprocess.CompletedProcess[str]:
    """Run one bounded probe command and normalize execution failures."""
    try:
        kwargs: dict[str, object] = {
            "capture_output": True,
            "text": True,
            "timeout": timeout,
        }
        if stdin is not None:
            kwargs["stdin"] = stdin
        if env is not None:
            kwargs["env"] = dict(env)
        result = runner(list(command), **kwargs)
    except FileNotFoundError as exc:
        raise KiroCapabilityError(
            "missing_executable",
            engine,
            "Kiro engine "
            f"'{engine.value}' cannot start because 'kiro-cli' was not found. "
            "Install Kiro CLI or select another provider.",
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise KiroCapabilityError(
            "timeout",
            engine,
            f"Kiro capability probe for engine '{engine.value}' timed out after {timeout}s.",
        ) from exc

    output = (result.stdout or "") + "\n" + (result.stderr or "")
    if result.returncode != 0 or not output.strip():
        raise KiroCapabilityError(
            "malformed_output",
            engine,
            f"Kiro capability probe for engine '{engine.value}' returned unusable help output.",
        )
    return result


def _is_formal_option_value(flag: str, value: Optional[str]) -> bool:
    """Return whether one option value has a recognized help-declaration form."""
    if value is None:
        return True
    if _METAVARIABLE_RE.fullmatch(value):
        return True
    if flag == "--agent-engine" and (
        _AGENT_ENGINE_VALUE_DECLARATION_RE.fullmatch(value)
        or _MALFORMED_AGENT_ENGINE_VALUES_RE.fullmatch(value)
    ):
        # Retain the selector's structured unsupported-v2 error path for
        # malformed engine-value declarations.
        return True
    return False


def _supports_declared_invocation(flag: str, variadic: bool, value: Optional[str]) -> bool:
    """Return whether CAO's exact invocation is compatible with one declaration."""
    if flag not in _REQUESTED_FLAGS:
        return True
    if variadic:
        return False
    if flag in _BARE_BOOLEAN_FLAGS:
        # ``[VALUE]`` leaves the bare invocation valid; required values do not.
        return value is None or value.startswith("[")
    if flag == "--agent-engine":
        # The separate engine-value parser below verifies the requested value.
        return True
    # CAO always supplies a value for --agent and --model.
    return value is not None


def _declared_option_flags(line: str) -> frozenset[str]:
    """Return invocation-compatible flags from one complete option declaration.

    Help output is untrusted capability input. A capability is advertised only
    when the formal declaration accepts the exact command shape CAO emits.
    """
    declaration = line.strip()
    if not declaration:
        return frozenset()

    short_variadic = False
    short_value: Optional[str] = None
    if declaration.startswith("-") and not declaration.startswith("--"):
        short_match = re.match(r"-[A-Za-z0-9](?P<variadic>\.\.\.)?", declaration)
        if not short_match:
            return frozenset()
        short_variadic = bool(short_match.group("variadic"))
        remainder = declaration[short_match.end() :]
        long_match = re.search(r"(?:,\s*|\s+)(?P<long>--[A-Za-z0-9][\w-]*)", remainder)
        if not long_match:
            return frozenset()
        short_value = remainder[: long_match.start()].strip() or None
        declaration = remainder[long_match.start("long") :]

    option_tokens = re.split(r",\s*(?=--)", declaration)
    parsed_options: list[tuple[str, bool, Optional[str]]] = []
    for index, option_token in enumerate(option_tokens):
        match = _OPTION_TOKEN_RE.fullmatch(option_token.strip())
        if not match:
            return frozenset()
        flag = match.group("flag")
        variadic = bool(match.group("variadic"))
        value = match.group("value")

        if index == 0 and short_value is not None:
            if not _is_formal_option_value(flag, short_value):
                return frozenset()
            if value is None:
                value = short_value
        if index == 0 and short_variadic:
            variadic = True
        if not _is_formal_option_value(flag, value):
            return frozenset()
        parsed_options.append((flag, variadic, value))

    return frozenset(
        flag
        for flag, variadic, value in parsed_options
        if _supports_declared_invocation(flag, variadic, value)
    )


def _flags_from_help(help_output: str) -> frozenset[str]:
    """Extract only known flags from complete option declaration lines."""
    advertised_flags: set[str] = set()
    for line in help_output.splitlines():
        advertised_flags.update(_declared_option_flags(line))
    return frozenset(_REQUESTED_FLAGS & advertised_flags)


def _agent_engines_from_help(help_output: str) -> frozenset[str]:
    """Extract explicitly declared ``--agent-engine`` values from wrapper help.

    Help output is untrusted capability input, so malformed declarations are
    deliberately ignored. A caller can use only values presented either on the
    selector declaration line or in its scoped ``possible values`` block.
    """
    lines = help_output.splitlines()
    for index, line in enumerate(lines):
        if "--agent-engine" not in _declared_option_flags(line):
            continue
        match = _AGENT_ENGINE_DECLARATION_RE.fullmatch(line)
        if match:
            declared_values = _parse_agent_engine_values(match.group("values"))
            if declared_values != frozenset({"ENGINE"}):
                return declared_values
        for detail_line in lines[index + 1 :]:
            if _declared_option_flags(detail_line):
                break
            possible_values = _POSSIBLE_VALUES_RE.fullmatch(detail_line.strip())
            if possible_values:
                return _parse_agent_engine_values(possible_values.group("values"))
    return frozenset()


def _parse_agent_engine_values(declaration: str) -> frozenset[str]:
    """Normalize one syntactically complete agent-engine value declaration."""
    return frozenset(
        value.strip() for value in re.split(r"\s*[|,]\s*", declaration.strip("<>[]{}"))
    )


def probe_kiro_capabilities(
    engine: KiroEngine,
    requested: Iterable[str],
    *,
    timeout: float = 5.0,
    chat_help_timeout: float = 10.0,
    runner: ProbeRunner = subprocess.run,
    executable: str = "kiro-cli",
    env: Optional[Mapping[str, str]] = None,
    allow_observed: bool = False,
) -> KiroCapabilities:
    """Probe the selected engine mechanism and each requested wrapper feature.

    ``allow_observed`` is supplied only by the sealed-home helper launch path;
    all other callers retain strict admission even when the operator opts in.

    Released wrappers keep chat-specific options out of root help. Chat help
    receives a closed stdin so the probe cannot enter interactive mode, and its
    timeout is independently configurable because wrapper startup can be slower
    than the root command.

    ``executable`` and ``env`` default to the PATH ``kiro-cli`` and the server
    environment. An ephemeral helper passes the absolute kiro-cli it will type
    into the pane and a CAO-owned ``KIRO_HOME``, so the binary probed is the
    binary launched (#1167 Phase 2). Only help and the version run: no session
    starts.
    """
    root_help_result = _run(runner, (executable, "--help"), timeout, engine, env=env)
    root_help_output = (root_help_result.stdout or "") + "\n" + (root_help_result.stderr or "")
    chat_help_result = _run(
        runner,
        (executable, "chat", "--help"),
        chat_help_timeout,
        engine,
        stdin=subprocess.DEVNULL,
        env=env,
    )
    chat_help_output = (chat_help_result.stdout or "") + "\n" + (chat_help_result.stderr or "")
    flags = _flags_from_help(root_help_output) | _flags_from_help(chat_help_output)
    agent_engines = _agent_engines_from_help(chat_help_output)

    version: Optional[str] = None
    try:
        version_result = _run(runner, (executable, "--version"), timeout, engine, env=env)
        version_output = (version_result.stdout or "") + "\n" + (version_result.stderr or "")
        version_match = _VERSION_RE.search(version_output) or _VERSION_RE.search(
            root_help_output + "\n" + chat_help_output
        )
        if version_match:
            version = version_match.group(1)
    except KiroCapabilityError as exc:
        if exc.kind not in {"malformed_output"}:
            raise
        version_match = _VERSION_RE.search(root_help_output + "\n" + chat_help_output)
        if version_match:
            version = version_match.group(1)

    # Both engines are selected by ``chat --agent-engine <value>`` (#1167). The
    # root ``--v3`` flag starts the same engine but is neither probed nor used.
    required = ["--agent-engine"]
    for capability in sorted(requested):
        try:
            required.append(_FLAG_CAPABILITIES[capability])
        except KeyError as exc:
            raise ValueError(f"Unknown Kiro capability requested: {capability!r}") from exc

    for flag in required:
        if flag not in flags:
            remedy = MISSING_FLAG_REMEDY if engine == KiroEngine.V3 else None
            raise KiroCapabilityError(
                "unsupported_capability",
                engine,
                missing_flag_message(engine, flag, version, remedy),
                capability=flag,
                version=version,
            )
    from cli_agent_orchestrator.services.settings_service import (
        kiro_v3_allow_unverified_versions,
        kiro_v3_observed_admission,
    )

    observed = (
        allow_observed
        and engine == KiroEngine.V3
        and version not in SUPPORTED_KIRO_CLI_VERSIONS
        and kiro_v3_observed_admission()
    )
    if observed and "v3" not in agent_engines:
        refusal = KiroV3ObservedRefusal(version, "--agent-engine does not advertise v3")
        raise KiroCapabilityError(
            refusal.code, engine, str(refusal), capability="--agent-engine=v3", version=version
        ) from refusal
    if not agent_engines:
        detail = f" Detected wrapper version: {version}." if version else ""
        raise KiroCapabilityError(
            "unsupported_capability",
            engine,
            f"Kiro engine '{engine.value}' requires Kiro wrapper help to advertise "
            f"'--agent-engine' with an explicit '{engine.value}' value, but it did not."
            f"{detail}",
            capability=f"--agent-engine={engine.value}",
            version=version,
        )
    if engine.value not in agent_engines:
        detail = f" Detected wrapper version: {version}." if version else ""
        raise KiroCapabilityError(
            "unsupported_capability",
            engine,
            f"Kiro engine '{engine.value}' requires '--agent-engine' to accept "
            f"'{engine.value}', but the wrapper did not advertise that value."
            f"{detail}",
            capability=f"--agent-engine={engine.value}",
            version=version,
        )
    if engine == KiroEngine.V3:
        # Strict mode requires a pinned row; observed mode must select an
        # eligible same-major schema. Checked on every create, never cached;
        # v2 is never affected.
        try:
            if observed:
                observed_kiro_v3_entry(
                    version, allow_unverified=kiro_v3_allow_unverified_versions()
                )
            else:
                kiro_v3_schema_for_cli_version(version)
        except (
            KiroV3UnsupportedVersionError,
            KiroV3ObservedRefusal,
            KiroV3UnverifiedVersionError,
        ) as exc:
            raise KiroCapabilityError(
                exc.code,
                engine,
                str(exc),
                capability="--version",
                version=version,
            ) from exc
    return KiroCapabilities(
        version=version,
        flags=flags,
        agent_engines=agent_engines,
    )


#: Removed from a v3 launch's environment (#1167): the variable that force-adds
#: MCP servers whatever ``tools`` says, the upgrader's agent-directory
#: override, an engine variable of unknown purpose, and any ``KIRO_HOME`` a
#: pane's rc files export (an installed v3 agent runs with the default Kiro
#: home). An ephemeral helper assigns its own ``KIRO_HOME`` instead of the last.
KIRO_V3_UNSET_ENV = (
    "ASBX_KIRO_MANDATORY_MCPS",
    "KIRO_AGENT_CONFIG_DIR",
    "KIRO_AGENT_ENGINE",
    "KIRO_HOME",
)


def build_kiro_command(
    engine: KiroEngine,
    agent_profile: str,
    *,
    model: Optional[str] = None,
    yolo: bool = False,
    effort: Optional[str] = None,
    executable: str = "kiro-cli",
    kiro_home: Optional[str] = None,
) -> list[str]:
    """Build a deterministic Kiro command without executing it.

    v3 (#1167) runs as ``/usr/bin/env -u … kiro-cli chat --agent-engine v3
    --trust-workspace --trust-all-tools [--model m] [--effort e] --agent <name>``.
    ``env`` is absolute so PATH order cannot swap it, and it execs kiro-cli, so
    the pane's exit-to-shell check is unchanged. Trust-all is always on for v3,
    and only together with the universal agent file's unconditional denies.

    ``executable`` and ``kiro_home`` are for an ephemeral helper, on v3 only
    (#1167 Phase 2). It names kiro-cli by the absolute path the server resolved
    and probed, because the pane's login shell can reorder PATH, and in place
    of ``-u KIRO_HOME`` it assigns ``KIRO_HOME=<home>``, which ``env`` applies
    after any rc file's export. A ``kiro_home`` needs an absolute
    ``executable``, and an ``executable`` holding ``=`` refuses (``env`` would
    take it as an assignment). With both unset every installed command, v3 or
    v2, is unchanged.

    There is deliberately no ``legacy_ui`` option, because ``--legacy-ui`` can
    no longer be combined with the engine CAO pins. kiro-cli rejects the pair
    outright ("Conflicting options: --legacy-ui cannot be used with
    --agent-engine=v2"), and the bare flag implicitly selects the v1 engine,
    which does not expose MCP tools to the model. Since CAO's whole
    orchestration surface (``assign``/``handoff``/``report_outcome``) arrives
    over MCP, a v1 launch yields an agent that starts cleanly and then cannot
    orchestrate — silently, because the MCP server itself still boots and logs
    "✓ cao-mcp-server loaded".

    The startup consent dialog that ``--legacy-ui`` used to suppress is now
    auto-answered after launch instead; see
    ``KiroCliProvider._wait_ready_accepting_trust_dialog``.
    """
    if engine != KiroEngine.V3 and (executable != "kiro-cli" or kiro_home is not None):
        raise ValueError("a per-launch kiro-cli or KIRO_HOME is only for the v3 engine")
    if (executable != "kiro-cli" and not os.path.isabs(executable)) or (
        kiro_home is not None and not os.path.isabs(kiro_home)
    ):
        raise ValueError("a per-launch kiro-cli and KIRO_HOME must be absolute paths")
    if kiro_home is not None and not os.path.isabs(executable):
        # A helper's command never resolves kiro-cli through the pane's PATH.
        raise ValueError("a per-launch KIRO_HOME needs the absolute kiro-cli the probe ran")
    if "=" in executable:
        # env would read it as NAME=VALUE and exec the next word instead.
        raise ValueError("a kiro-cli path holding '=' would be read by env as an assignment")
    if engine == KiroEngine.V3:
        command = ["/usr/bin/env"]
        for name in KIRO_V3_UNSET_ENV:
            if name == "KIRO_HOME" and kiro_home is not None:
                continue
            command.extend(["-u", name])
        if kiro_home is not None:
            command.append(f"KIRO_HOME={kiro_home}")
        command.extend(
            [
                executable,
                "chat",
                "--agent-engine",
                KiroEngine.V3.value,
                "--trust-workspace",
                "--trust-all-tools",
            ]
        )
    else:
        command = ["kiro-cli", "chat", "--agent-engine", KiroEngine.V2.value]
        if yolo:
            command.append("--trust-all-tools")
    if model:
        command.extend(["--model", model])
    if effort:
        command.extend(["--effort", effort])
    command.extend(["--agent", agent_profile])
    return command


def requested_kiro_capabilities(
    engine: KiroEngine, *, model: Optional[str], yolo: bool, effort: Optional[str] = None
) -> set[str]:
    """Return every wrapper feature used by the launch lifecycle.

    ``ui`` (``--legacy-ui``) is deliberately absent: there is no longer a
    legacy-UI retry to verify, because the flag is incompatible with
    ``--agent-engine=v2`` and its bare form drops the wrapper to the v1 engine,
    which serves no MCP tools. Requiring it would also reject wrappers that are
    otherwise fully usable. See ``build_kiro_command``.
    """
    requested = {"profile"}
    if model:
        requested.add("model")
    if effort:
        requested.add("effort")
    if engine == KiroEngine.V2 and yolo:
        requested.add("trust")
    if engine == KiroEngine.V3:
        # Every v3 launch passes both (#1167), whatever ``yolo`` says.
        requested.update(("trust", "trust_workspace"))
    return requested


_EFFORT_VALUE = re.compile(r"[a-z][a-z0-9_-]{0,31}")


def kiro_effort_value(effort: object) -> str:
    """An ``--effort`` value, checked: a lowercase level, never something read as a flag.

    Passed through unchanged (kiro-cli checks it against the model's own
    levels). Shared by a profile's ``kiroConfig.effort`` and a launch plan's
    effort, so both are held to one rule.
    """
    if not isinstance(effort, str) or not _EFFORT_VALUE.fullmatch(effort):
        raise ValueError("kiroConfig.effort must be a lowercase level such as low, medium or high")
    return effort


def kiro_effort(profile: object) -> Optional[str]:
    """The ``--effort`` value a profile's ``kiroConfig.effort`` sets, or None.

    Passed through unchanged (kiro-cli checks it against the model's own
    levels). A value that could be read as another flag is refused, not
    dropped. Provisional (#1074 M8); defined exactly as #1074 does.
    """
    config = getattr(profile, "kiroConfig", None)
    if not isinstance(config, dict) or config.get("effort") is None:
        return None
    return kiro_effort_value(config["effort"])
