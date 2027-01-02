"""Kiro agent identity: run the agent CAO asked for, or nothing (#1074).

kiro-cli does not refuse an ``--agent`` it cannot load. It prints ``agent "<name>"
not found, using "kiro_default"`` and starts its built-in default agent, which has
every built-in tool (shell, write, use_aws and more). Measured on kiro-cli 2.32.0;
the same fallback follows an agent file that does not parse. kiro-cli 2.35.1's v3
engine does the same with its ``Default`` agent (read, write, shell and web), for
a missing name, a v2-only file and an invalid one (#1167). CAO therefore checks
identity twice, and both checks fail closed:

1. Before launch (``kiro_agent_defined``): one of the agent directories in
   ``kiro_agent_dirs`` must define the name. ``terminal_service.create_terminal``
   refuses otherwise, before any window exists. A project folder's own agent of
   that name would run instead, so it refuses too
   (``kiro_workspace.check_kiro_workspace_agent``, #1130).
2. After launch, before any task is typed (``require_header_identity``): every
   TUI header row on the screen, ``<agent> · <model> · ◔ N% · ...``, must name
   the agent, and kiro-cli must not have printed a fallback notice for it.
   ``KiroCliProvider.initialize`` raises otherwise, and the creation path closes
   the terminal's window: a synchronous create rolls back, and a deferred create
   always reclaims the runtime, keeping only the failure record. Nothing is
   delivered.

The running agent can still change later, for example to plan mode. Before each
send, ``require_running_agent`` therefore reads the same header again (#1135).

Check 1 deliberately over-accepts: an agent file it counts that kiro-cli then
does not load still ends at check 2, which reads what kiro-cli actually started.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Mapping, Optional, Sequence

from cli_agent_orchestrator.utils.path_validation import flatten_path_separators
from cli_agent_orchestrator.utils.start_failure import StartFailure, StartReason
from cli_agent_orchestrator.utils.text import strip_terminal_escapes

logger = logging.getLogger(__name__)

# Agents a launch may never be identified as, whatever was requested: kiro-cli's
# built-in fallback, and the tool-less default agent proposed for CAO-owned Kiro
# homes. Provisional (#1074): an explicit request for either is refused too.
# ``Default`` is the v3 engine's fallback as its header draws it, and ``default``
# as its fallback notice names it. Provisional (#1167): both spellings, exactly,
# and an explicit request for either is refused like ``kiro_default``.
KIRO_FALLBACK_AGENTS = frozenset({"kiro_default", "cao-null", "Default", "default"})

# The TUI header row: agent, model, up to ``_MAX_EXTRA_COLUMNS`` short columns,
# then the context gauge and percentage. The extra columns are the effort and
# thinking settings: ``v2ro · claude-haiku-5.5 · low · ◔ 2%`` on v2 with
# ``--effort low``, ``v3ro · claude-haiku-5.5 · thinking · low · ◔ 1%`` on v3 with
# a pinned thinking model (kiro-cli 2.35.1). Provisional (#1167): at most 3 extra
# columns of at most 16 characters each, with no ``·`` or whitespace, so a long
# line holding a ``·`` and a percentage does not read as a header. The gauge
# glyph is not pinned (``◔`` in every capture so far, at 0-14%), and the row
# continues with auth and cwd columns that vary by version. Matching the gauge
# keeps a wrapped cwd column (``~/project · (main)``) from reading as a header.
# Only rows of this shape, starting at column 0, are read: the requested name
# also appears in the echoed launch command and in kiro-cli's fallback warning,
# so searching the pane for it would accept the fallback.
_MAX_EXTRA_COLUMNS = 3
_MAX_EXTRA_COLUMN_CHARS = 16
_HEADER_ROW = re.compile(
    r"^(?P<agent>[^\s·]+)\s+·\s+(?P<model>[^\s·]+)"
    rf"(?:\s+·\s+[^\s·]{{1,{_MAX_EXTRA_COLUMN_CHARS}}}){{0,{_MAX_EXTRA_COLUMNS}}}"
    r"\s+·\s+\S\s*\d{1,3}%"
)

# kiro-cli's notice that it did not start the agent asked for, drawn above the
# header: ``agent "<name>" not found, using "kiro_default"`` on v2, and on
# 2.35.1's v3 engine ``… not found, using "default"``, ``… needs upgrading for
# this agent engine, using "default"`` and ``… has an invalid config, using
# "default"``. Every capture's header names the fallback too; the notice also
# refuses a screen whose header happens to name the requested agent.
# Provisional (#1167): on either engine, a notice naming the requested agent
# refuses, whatever reason and fallback it gives; a notice naming another agent
# does not refuse on its own, and the header decides.
_FALLBACK_NOTICE = re.compile(
    r'\bagent "(?P<requested>[^"\n]{1,256})" (?P<cause>[^\n]{1,160}?),'
    r' using "(?P<fallback>[^"\n]{1,64})"'
)
# The cause of a notice that says the agent is not there at all (both engines): only that one
# is ``profile_missing``; any other cause (``needs upgrading for this agent engine``, ``has an
# invalid config``) is an agent kiro-cli has and did not load, ``profile_not_loaded``.
NOT_FOUND_CAUSE = "not found"

# A header name kiro-cli could not draw whole: elided with an ellipsis, or cut by
# a wrap (``header_agents`` marks a fragment whose start is on the row above with
# a leading ``…``). Such a name identifies no agent. Provisional (#1074).
ELLIPSIS = "…"

# Kiro's plan mode replaces the agent's name in the header with ``Plan``, and
# shows how to leave it. Provisional (#1074): measured by a reviewer on
# kiro-cli 2.35.1; not yet in a captured fixture.
PLAN_MODE_AGENT = "Plan"
_PLAN_MODE_HINT = re.compile(r"exit plan mode", re.IGNORECASE)

# Rows the TUI draws as rules (``────``). The row above every captured header is one.
_RULE_ROW = re.compile(r"^[\u2500-\u257f\-=_]+$")

# What Kiro draws below its header (``_is_live_header``): the input row, then the rows
# of a draft or of an open command menu, then a rule with the menu's key hint.
_INPUT_ROW = re.compile(r"^(?:›| (?:Ask a question|Kiro is working)\b)")
_DRAFT_OR_MENU_ROW = re.compile(r"^(?:[ ›❯/]|\(\+\d)")
_MENU_RULE_ROW = re.compile(r"^ ?─{10,}\s*$")
_MENU_HINT_ROW = re.compile(r"^ +esc to ")
# Rows a narrow pane may wrap from the header, between it and the input row.
_MAX_WRAPPED_ROWS = 3

# Agent files above this size are not parsed while looking for a ``name``.
_MAX_AGENT_FILE_BYTES = 1024 * 1024


class KiroAgentIdentityError(ValueError):
    """A Kiro launch whose agent identity is unknown or wrong; nothing was delivered.

    ``kind`` is one of ``agent_not_found``, ``fallback_agent``,
    ``workspace_agent`` and ``workspace_agent_unreadable`` (refused before
    launch), or ``header_not_found`` and ``identity_mismatch`` (refused
    after kiro-cli started and before any task was typed). A send to a running
    agent is refused with ``agent_changed`` or ``header_not_found`` (#1135).
    Provisional (#1074):
    these kinds and the 400 they map to are not yet settled public strings.
    """

    def __init__(
        self,
        kind: str,
        agent: str,
        message: str,
        *,
        observed: Optional[str] = None,
        reason: Optional[StartReason] = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.agent = agent
        self.observed = observed
        # set where one ``kind`` covers several causes (``identity_mismatch``)
        self.reason = reason

    def start_failure(self) -> StartFailure:
        """``POST /sessions``'s ``reason`` for this refusal: the one its raise site gave, else
        its kind's (``_IDENTITY_START_REASONS``)."""
        if self.reason is not None:
            return StartFailure(self.reason)
        return StartFailure(_IDENTITY_START_REASONS.get(self.kind, StartReason.UNKNOWN))


#: A refusal's ``kind`` -> why the start failed. ``identity_mismatch`` is kiro-cli starting
#: another agent (its fallback) because the expected one is not installed for it; its raise
#: sites give ``profile_not_loaded`` instead where the screen says kiro-cli has the agent and did
#: not load it (plan mode, several agents' headers, a notice whose cause is not "not found").
_IDENTITY_START_REASONS = {
    "fallback_agent": StartReason.PROFILE_REFUSED,
    "agent_not_found": StartReason.PROFILE_MISSING,
    "identity_mismatch": StartReason.PROFILE_MISSING,
    "header_not_found": StartReason.IDENTITY_UNCONFIRMED,
}


def kiro_agent_dirs(
    installed_dir: os.PathLike[str] | str,
    env_vars: Optional[Mapping[str, str]] = None,
) -> List[Path]:
    """The user's agent directories, where the pre-launch check looks for a Kiro agent.

    ``~/.kiro/agents`` and ``$KIRO_HOME/agents`` for each absolute ``KIRO_HOME``
    in the forwarded launch env or the server env (kiro-cli treats a relative
    ``KIRO_HOME`` as ``~/.kiro``), which kiro-cli reads; plus ``installed_dir``,
    the directory ``cao install`` writes. kiro-cli reads that one only when it is
    one of the others: a ``CAO_AGENTS_DIR`` elsewhere passes this check, and the
    launch is then refused at the header check instead. A v3 launch is refused
    before this check (``kiro_v3_agents_dir_unsupported``), because an older file
    of the same name in ``~/.kiro/agents`` would pass the header check.
    Duplicates are dropped and order is kept.

    kiro-cli also reads the launch folder's ``.kiro/agents``. An agent there
    refuses the launch (#1130), so it is not a place to find one. This list only
    finds agents: ``kiro_workspace.kiro_launch_agent_dirs`` names the folders that
    check exempts.
    """
    candidates = [Path(installed_dir), Path.home() / ".kiro" / "agents"]
    for kiro_home in ((env_vars or {}).get("KIRO_HOME"), os.environ.get("KIRO_HOME")):
        if kiro_home and os.path.isabs(kiro_home):
            candidates.append(Path(kiro_home) / "agents")
    unique: List[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        key = os.path.realpath(candidate)
        if key not in seen:
            seen.add(key)
            unique.append(candidate)
    return unique


def _open_without_waiting(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NONBLOCK)  # never waits for a pipe's writer


def _read_agent_file(path: Path) -> bytes:
    """The content of ``path``; type and size are checked on the file that is read."""
    with open(path, "rb", opener=_open_without_waiting) as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, "not a regular file")
        if info.st_size <= _MAX_AGENT_FILE_BYTES:
            content = file.read(_MAX_AGENT_FILE_BYTES + 1)
            if len(content) <= _MAX_AGENT_FILE_BYTES:
                return content
    raise OSError(errno.EFBIG, "too large to check")


def _declares_name(path: Path, agent: str, strict: bool) -> bool:
    """True when ``path`` is a JSON agent spec whose ``name`` is ``agent``."""
    try:
        data = json.loads(_read_agent_file(path).decode("utf-8"))
    except (FileNotFoundError, IsADirectoryError):
        return False  # a dangling link, or a folder
    except OSError as exc:
        if strict:
            raise OSError(exc.errno, exc.strerror, str(path)) from exc
        return False
    except (ValueError, RecursionError):
        # RecursionError: deeply nested JSON. An unparsable file declares nothing.
        return False
    return isinstance(data, dict) and data.get("name") == agent


def _entries(directory: Path, strict: bool) -> List[Path]:
    """What ``directory`` holds, sorted; nothing when it is missing or a file."""
    try:
        return sorted(directory.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError:
        if strict:
            raise
        return []


def find_kiro_agent(agent: str, directory: Path, *, strict: bool = False) -> Optional[Path]:
    """The spec in ``directory`` that kiro-cli could load as ``agent``, or None.

    Counts ``<dir>/<agent>.json`` (what ``cao install`` writes), an
    ``<dir>/<agent>/`` directory holding a JSON spec (the layout AIM installs,
    see docs/kiro-cli.md), and any ``*.json`` at most one level down whose
    ``name`` is ``agent``. What cannot be read is skipped, or with ``strict``
    raised as the ``OSError`` that names it.
    """
    stem = flatten_path_separators(agent)
    named = directory / f"{stem}.json"
    if os.path.isfile(named):
        return named
    entries = _entries(directory, strict)
    nested = {entry: _entries(entry, strict) for entry in entries}
    own = nested.get(directory / stem, [])
    specs = [*entries, *(spec for inside in nested.values() for spec in inside)]
    for spec in [*own, *specs]:
        if spec.suffix != ".json":
            continue
        if (spec in own and spec.is_file()) or _declares_name(spec, agent, strict):
            return spec
    return None


def kiro_agent_defined(agent: str, directories: Iterable[Path]) -> bool:
    """True when one of ``directories`` holds an agent spec kiro-cli could load as ``agent``.

    Whether kiro-cli then loads the file is not decided here; the header check
    after launch is what proves it. Kiro's built-in agents (``kiro_help``,
    ``kiro_planner``) have no file, so they never count: provisional (#1074),
    CAO launches installed agent files only.
    """
    return any(find_kiro_agent(agent, directory) is not None for directory in directories)


def require_kiro_agent_defined(agent: str, directories: List[Path]) -> None:
    """Refuse a Kiro launch, before it starts, whose agent kiro-cli would not load.

    The directories searched are logged on the server, not put in the message:
    the API returns it as the 400 body, and in shared-server mode the caller is
    not the server's user, so absolute home and workspace paths stay out of it.

    Raises:
        KiroAgentIdentityError: ``fallback_agent`` for a name in
            ``KIRO_FALLBACK_AGENTS``, ``agent_not_found`` when no directory
            defines the name.
    """
    if agent in KIRO_FALLBACK_AGENTS:
        raise KiroAgentIdentityError(
            "fallback_agent",
            agent,
            f"Kiro agent '{agent}' is refused: it is the agent a Kiro launch falls back to "
            f"when the requested one cannot be loaded, so its header cannot show that "
            f"the request was honored. Launch an installed CAO profile instead.",
        )
    if not kiro_agent_defined(agent, directories):
        logger.warning(
            "Kiro agent %r not found; searched: %s",
            agent,
            ", ".join(str(d) for d in directories),
        )
        raise KiroAgentIdentityError(
            "agent_not_found",
            agent,
            f"Kiro agent '{agent}' was not found in any agent directory CAO searches "
            f"(the directory `cao install` writes, ~/.kiro/agents and $KIRO_HOME/agents; "
            f"the server log lists them). kiro-cli "
            f"would not refuse it: it would start its built-in 'kiro_default' agent, "
            f"with every built-in tool, instead. Nothing was launched. Remedy: "
            f"`cao install {agent} --provider kiro_cli`, then retry.",
        )


def header_agents(pane: str) -> List[str]:
    """The agents named by the Kiro TUI header rows in ``pane``, in screen order, once each.

    A header row starts at column 0, as kiro-cli draws it in every capture so
    far (2.x to 2.35.1, v2 and v3). An indented row of header shape, such as a
    wrapped cwd column or a composer continuation line, is not one.

    No single row is taken as the live header. The composer, its hint and the
    right-hand cwd column all render below it, so the last row of header shape
    is not necessarily kiro-cli's. ``require_header_identity`` therefore
    accepts only a screen whose header rows all name the expected agent.

    A name is returned as drawn, so an elided one keeps its ellipsis. A header
    row directly under a bare word that is not a rule is a name cut by a wrap:
    its fragment is returned with a leading ``…``. Either is a partial name
    (``is_partial_agent_name``), never an identity.
    """
    return list(dict.fromkeys(_header_names(pane)))


def _header_names(pane: str) -> List[str]:
    """The agent of every header row in ``pane``, in screen order (see ``header_agents``)."""
    names: List[str] = []
    previous = ""
    for row in strip_terminal_escapes(pane).splitlines():
        match = _HEADER_ROW.match(row)
        if match:
            agent = match.group("agent")
            names.append(ELLIPSIS + agent if _ends_a_wrapped_name(previous) else agent)
        previous = row
    return names


def _is_live_header(below: Sequence[str]) -> bool:
    """True when the rows ``below`` a header row are only what Kiro draws there.

    A row of header shape in the conversation has other text below it. Read from
    every captured screen with a header (2.25 to 3.14.0); an unknown layout is False.
    """
    rows = [row for row in below if row.strip()]
    at = next((i for i, row in enumerate(rows) if _INPUT_ROW.match(row)), None)
    if at is None or at > _MAX_WRAPPED_ROWS or any(map(_MENU_RULE_ROW.match, rows[:at])):
        return False
    rows = rows[at:]
    rule = next((i for i, row in enumerate(rows) if _MENU_RULE_ROW.match(row)), len(rows))
    return all(map(_DRAFT_OR_MENU_ROW.match, rows[:rule])) and all(
        map(_MENU_HINT_ROW.match, rows[rule + 1 :])
    )


def _live_header_name(pane: str) -> Optional[str]:
    """The agent of the lowest header row, when that row is Kiro's own; None otherwise."""
    rows = strip_terminal_escapes(pane).splitlines()
    at = next((i for i in reversed(range(len(rows))) if _HEADER_ROW.match(rows[i])), None)
    if at is None or not _is_live_header(rows[at + 1 :]):
        return None
    return _header_names("\n".join(rows[max(at - 1, 0) : at + 1]))[-1]


def header_model(pane: str, agent: str) -> Optional[str]:
    """The model column of the first header row naming ``agent``, for the audit; None if none does.

    Read with the identity check's own row shape, so extra effort and thinking
    columns never shift it. Audited, never enforced (#1167 Phase 2).
    """
    for row in strip_terminal_escapes(pane).splitlines():
        match = _HEADER_ROW.match(row)
        if match and match.group("agent") == agent:
            return match.group("model")
    return None


def fallback_notice(pane: str, agent: str) -> Optional[str]:
    """The agent kiro-cli says it used instead of ``agent``, from its first fallback
    notice in ``pane`` that names ``agent``; None when no notice names it.

    A notice is read anywhere on a row, unlike a header row: it only ever
    refuses a launch, so a row that merely quotes one fails closed. Notices
    naming another agent are skipped.
    """
    match = _notice_for(pane, agent)
    return None if match is None else match.group("fallback")


def fallback_notice_cause(pane: str, agent: str) -> Optional[str]:
    """What that same notice says of ``agent`` (``not found``, ``needs upgrading for this
    agent engine``, ``has an invalid config``); None when no notice names it."""
    match = _notice_for(pane, agent)
    return None if match is None else match.group("cause").strip()


def _notice_for(pane: str, agent: str) -> Optional[re.Match[str]]:
    for match in _FALLBACK_NOTICE.finditer(strip_terminal_escapes(pane)):
        if match.group("requested") == agent:
            return match
    return None


def _fallback_reason(cause: Optional[str]) -> Optional[StartReason]:
    """``profile_not_loaded`` for a notice whose cause is not "not found", else None (the
    kind's own reason)."""
    if cause is None or cause == NOT_FOUND_CAUSE:
        return None
    return StartReason.PROFILE_NOT_LOADED


def _ends_a_wrapped_name(row: str) -> bool:
    """True when ``row`` could be the start of a header name wrapped onto the next row."""
    text = row.rstrip()
    return bool(text) and not any(c.isspace() for c in text) and not _RULE_ROW.match(text)


def is_partial_agent_name(name: str) -> bool:
    """True for a header name kiro-cli could not draw whole: elided or wrapped."""
    return ELLIPSIS in name or name.endswith("...")


def in_plan_mode(pane: str) -> bool:
    """True when ``pane`` shows Kiro's plan mode: a ``Plan`` header and its exit hint."""
    text = strip_terminal_escapes(pane)
    return PLAN_MODE_AGENT in header_agents(text) and bool(_PLAN_MODE_HINT.search(text))


def identity_readable(observed: Sequence[str]) -> bool:
    """True when at least one header row names an agent in full."""
    return any(not is_partial_agent_name(name) for name in observed)


def require_header_identity(
    expected: str,
    observed: Sequence[str],
    *,
    plan_mode: bool = False,
    fallback: Optional[str] = None,
    fallback_cause: Optional[str] = None,
) -> None:
    """Refuse a started Kiro session unless every header row named ``expected``.

    ``observed`` is ``header_agents`` of the pane. Called before any task is
    typed, so a refusal means nothing reached the wrong agent. Whoever adds a
    row of header shape to the screen cannot remove kiro-cli's own header, so a
    screen whose header rows name more than one agent fails closed, wherever
    the rows are. Provisional (#1074): unanimity, rather than any one row.

    A partial name (elided or wrapped) identifies no agent. With no full name
    that disagrees it is ``header_not_found``, the class a TUI change gives,
    not ``identity_mismatch``. ``plan_mode`` says the screen stayed in Kiro's
    plan mode, whose ``Plan`` header hides the agent's name: a mismatch, unless
    ``Plan`` is the agent asked for. ``fallback`` is the agent a fallback
    notice for ``expected`` on the screen names (``fallback_notice``): it
    refuses a screen the header rows would pass, and leaves any other
    refusal's kind as the header gives it. ``fallback_cause`` is what that
    notice says of ``expected`` (``fallback_notice_cause``).

    The start reason (``KiroAgentIdentityError.start_failure``): an
    ``identity_mismatch`` is ``profile_missing`` (not installed for kiro-cli)
    only when kiro-cli started another agent and said nothing else, or said
    the agent was "not found". Plan mode, several agents' headers, and a
    notice with another cause (needs upgrading, an invalid config) are
    ``profile_not_loaded``: kiro-cli has the agent and did not load it.

    Raises:
        KiroAgentIdentityError: ``header_not_found`` when no header row names an
            agent in full, or a partial name sits beside the expected one;
            ``identity_mismatch`` when a full name is another agent's (plan
            mode's ``Plan`` included), the only one names a fallback, or the
            screen shows a fallback notice for ``expected``.
    """
    names = list(dict.fromkeys(observed))
    full = [name for name in names if not is_partial_agent_name(name)]
    listed = ", ".join(f"'{name}'" for name in names)
    if not names:
        raise KiroAgentIdentityError(
            "header_not_found",
            expected,
            f"Kiro agent identity not confirmed for '{expected}': no TUI header row "
            f"('<agent> · <model> · ◔ N%') was found after kiro-cli started, so CAO "
            f"cannot tell which agent is running. No task was sent. A kiro-cli TUI "
            f"change can cause this; check the kiro-cli version.",
        )
    if plan_mode and expected != PLAN_MODE_AGENT and full == [PLAN_MODE_AGENT]:
        raise KiroAgentIdentityError(
            "identity_mismatch",
            expected,
            f"Kiro agent identity not confirmed for '{expected}': the pane stayed in "
            f"Kiro's plan mode, whose header shows '{PLAN_MODE_AGENT}' instead of the "
            f"agent's name, so CAO cannot tell which agent is running. No task was "
            f"sent. Launch the agent so that it does not start in plan mode, then retry.",
            observed=", ".join(names),
            reason=StartReason.PROFILE_NOT_LOADED,
        )
    if any(name != expected for name in full) and len(names) > 1:
        raise KiroAgentIdentityError(
            "identity_mismatch",
            expected,
            f"Kiro agent identity not confirmed for '{expected}': the screen shows TUI "
            f"header rows for more than one agent ({listed}), so CAO cannot tell which "
            f"agent is running. No task was sent. kiro-cli may have fallen back to its "
            f"built-in agent: check `kiro-cli agent list` for errors, and the launch "
            f"directory for a name that renders like a Kiro header, then retry.",
            observed=", ".join(names),
            reason=StartReason.PROFILE_NOT_LOADED,
        )
    if len(full) < len(names):
        beside = " beside a full one" if full else ""
        raise KiroAgentIdentityError(
            "header_not_found",
            expected,
            f"Kiro agent identity not confirmed for '{expected}': the TUI header shows a "
            f"partial agent name{beside} ({listed}), elided or wrapped by a narrow pane "
            f"or a long name, so CAO cannot tell which agent is running. No task was "
            f"sent. Widen the pane or use a shorter agent name, then retry.",
            observed=", ".join(names),
        )
    (observed_agent,) = full
    if observed_agent != expected or observed_agent in KIRO_FALLBACK_AGENTS:
        raise KiroAgentIdentityError(
            "identity_mismatch",
            expected,
            f"Kiro started agent '{observed_agent}' instead of '{expected}'. kiro-cli falls "
            f"back to its built-in agent when the requested one is missing or does not "
            f"load. No task was sent. Remedy: `cao install {expected} --provider "
            f"kiro_cli`, check `kiro-cli agent list` for errors, then retry. If "
            f"CAO_AGENTS_DIR is set, kiro-cli reads it only when it is ~/.kiro/agents "
            f"or $KIRO_HOME/agents.",
            observed=observed_agent,
            reason=_fallback_reason(fallback_cause),
        )
    if fallback is not None:
        raise KiroAgentIdentityError(
            "identity_mismatch",
            expected,
            f"Kiro agent identity not confirmed for '{expected}': the header names it, "
            f"but kiro-cli printed that it did not load that agent and is using "
            f"'{fallback}' instead, so CAO cannot tell which agent is running. No task "
            f"was sent. Check `kiro-cli agent list` for errors and that the agent file "
            f"loads on this Kiro engine, then retry.",
            observed=fallback,
            reason=(
                StartReason.PROFILE_MISSING
                if fallback_cause == NOT_FOUND_CAUSE
                else StartReason.PROFILE_NOT_LOADED
            ),
        )


@dataclass(frozen=True)
class HeaderView:
    """What one read of the screen says about the running agent."""

    agents: List[str]
    """``header_agents`` of the screen."""
    current: Optional[str]
    """The agent of Kiro's own header row, just above the input box; None when it is hidden."""
    plan_mode: bool
    """The screen is in plan mode, and plan mode is not the agent asked for."""
    fallback: Optional[str]
    """``fallback_notice`` for the agent asked for."""
    fallback_cause: Optional[str] = None
    """``fallback_notice_cause`` for the agent asked for: what the notice says of it."""


def read_header(pane: str, expected: str) -> HeaderView:
    """Read ``pane`` for the start check and for the check before each send (#1135)."""
    return HeaderView(
        agents=header_agents(pane),
        current=_live_header_name(pane),
        plan_mode=expected != PLAN_MODE_AGENT and in_plan_mode(pane),
        fallback=fallback_notice(pane, expected),
        fallback_cause=fallback_notice_cause(pane, expected),
    )


def require_running_agent(expected: str, current: Optional[str]) -> None:
    """Refuse a send unless ``current``, the agent the header names now, is ``expected`` (#1135).

    Only Kiro's own header row counts here (``_is_live_header``). The start check
    wants every row to agree, but by now the screen holds a conversation, which can
    quote a header or kiro-cli's fallback notice.

    Raises:
        KiroAgentIdentityError: ``agent_changed`` when the header names another
            agent, ``header_not_found`` when it cannot be read.
    """
    if current == expected:
        return
    if current is None or is_partial_agent_name(current):
        raise KiroAgentIdentityError(
            "header_not_found",
            expected,
            f"CAO cannot read which Kiro agent is running, so it did not type this message. The "
            f"row above the input box that names the agent ('<agent> · <model> · ◔ N%') is hidden "
            f"or cut off. Close any open panel or widen the window, then send again.",
            observed=current,
        )
    raise KiroAgentIdentityError(
        "agent_changed",
        expected,
        f"The Kiro agent in this terminal is now '{current}', not '{expected}', so CAO did not "
        f"type this message. Switch back to '{expected}' in the terminal (Shift+Tab leaves plan "
        f"mode), or start a new terminal, then send again.",
        observed=current,
    )
