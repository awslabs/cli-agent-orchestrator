"""ConfigService — single reader for CAO's unified configuration.

Unifies the two config surfaces named in issue #357:

- ``~/.aws/cli-agent-orchestrator/settings.json`` (the ``agent_dirs``,
  ``extra_agent_dirs``, ``extra_skill_dirs``, ``server``, ``memory`` sections
  already served by :mod:`services.settings_service`)
- ``~/.aws/cli-agent-orchestrator/config.json`` (``terminal_backend`` /
  ``herdr_session``, previously read inline by ``backends/factory.py``)

into one ``settings.json`` file plus a single ``CAO_*`` env-var registry,
resolved through one precedence chain everywhere:

    CLI flag > CAO_* env var > config file > built-in default

``ConfigService.get()`` is the front door. For sections already backed by
tested logic in ``settings_service`` (agents, skills, server, memory) it
delegates there so existing validation/clamping behavior is preserved
byte-for-byte. For the sections that had no home before this issue
(terminal, apps, auth, network, logging) it owns the file section directly
under the *nested* schema described in issue #357.

``.env`` handling (``utils/env.py``) is out of scope — untouched.
"""

import json
import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field

from cli_agent_orchestrator.constants import CAO_HOME_DIR
from cli_agent_orchestrator.models.provider_context import (
    SERVER_CONTEXT_DEFAULTS,
    validate_context_value,
)
from cli_agent_orchestrator.services import settings_service
from cli_agent_orchestrator.services.memory_injection_v2 import PROVIDER_BUDGETS
from cli_agent_orchestrator.services.vault.config import VaultConfig
from cli_agent_orchestrator.utils import workplace_plan
from cli_agent_orchestrator.utils.atomic_file import locked_atomic_rewrite, locked_atomic_write

logger = logging.getLogger(__name__)


# =============================================================================
# Schema — the typed shape of the unified config (issue #357). Each section
# below is a Pydantic model so the schema is self-documenting and validated;
# ``get_config()`` assembles one from resolved values (env > file > default).
# =============================================================================


class AgentsConfig(BaseModel):
    dirs: Dict[str, str] = Field(default_factory=dict)
    extra_dirs: List[str] = Field(default_factory=list)
    disabled_dirs: List[str] = Field(default_factory=list)
    roles: Dict[str, List[str]] = Field(default_factory=dict)


class SkillsConfig(BaseModel):
    extra_dirs: List[str] = Field(default_factory=list)


class ServerConfig(BaseModel):
    mcp_request_timeout: int = 30
    event_bus_max_queue_size: int = 1024
    provider_init_timeout: int = 60
    claude_prompt_cache_ttl: Optional[Literal["5m", "1h"]] = None
    claude_auto_compact_tokens: Optional[int] = None
    codex_auto_compact_tokens: Optional[int] = None
    startup_prompt_handler_timeout: int = 20


class LifecycleConfig(BaseModel):
    enabled: bool = False


class MemoryParserConfig(BaseModel):
    lenient: bool = True


class InjectionConfig(BaseModel):
    clear_on_empty: bool = True
    v1_fixes: bool = True
    write_project_files: bool = False
    mode: Literal["v1", "v2"] = "v1"
    budget_chars: Dict[str, int] = Field(default_factory=lambda: PROVIDER_BUDGETS.copy())
    pinned_rules: List[str] = Field(default_factory=list)
    note_rulings: List[str] = Field(default_factory=list)
    lessons: bool = False


_INJECTION_V2_DEFAULTS = {
    "mode": "v1",
    "budget_chars": PROVIDER_BUDGETS,
    "pinned_rules": [],
    "note_rulings": [],
    "lessons": False,
}


class RecallConfig(BaseModel):
    v2_fields: bool = False


class RankingConfig(BaseModel):
    default_sort: Literal["recency", "bm25"] = "recency"


class DreamConfig(BaseModel):
    retention_days: int = 7


class RelationshipsConfig(BaseModel):
    content_links: bool = False


class SupersedeConfig(BaseModel):
    auto: bool = False


class MemoryConfig(BaseModel):
    enabled: bool = True
    receipt: dict[str, bool] = Field(default_factory=lambda: {"enabled": False})
    store_scope_feedback: dict[str, bool] = Field(default_factory=lambda: {"enabled": False})
    store_similar: dict[str, bool] = Field(default_factory=lambda: {"enabled": False})
    usage_receipt: dict[str, bool] = Field(default_factory=lambda: {"enabled": False})
    explain_enabled: bool = True
    non_accessing_inspection: bool = True
    parser: MemoryParserConfig = Field(default_factory=MemoryParserConfig)
    recall: RecallConfig = Field(default_factory=RecallConfig)
    relationships: RelationshipsConfig = Field(default_factory=RelationshipsConfig)
    supersede: SupersedeConfig = Field(default_factory=SupersedeConfig)
    entities: dict[str, Any] = Field(default_factory=lambda: {"enabled": False, "aliases": {}})
    lifecycle: LifecycleConfig = Field(default_factory=LifecycleConfig)
    injection: InjectionConfig = Field(default_factory=InjectionConfig)
    ranking: RankingConfig = Field(default_factory=RankingConfig)
    dream: DreamConfig = Field(default_factory=DreamConfig)
    compile_mode: str = "llm"
    flush_threshold: float = 0.85
    compile_timeout_s: float = 120.0
    lint_enabled: bool = True
    vault: VaultConfig = Field(default_factory=VaultConfig)


class KeepFinishedConfig(BaseModel):
    """``terminal.keep_finished`` (#1225 phase 1). Validated by settings_service."""

    enabled: bool = False
    idle_window_minutes: int = 60
    max_per_session: int = 5
    on_cap: str = "teardown_oldest"


class IdleTimeoutConfig(BaseModel):
    """``terminal.idle_timeout`` (#89). Validated by settings_service."""

    enabled: bool = False
    idle_minutes: int = 60


class TerminalConfig(BaseModel):
    backend: str = "tmux"
    herdr_session: str = "cao"
    herdr_auto_start: bool = True
    herdr_app_session: str = "cao"
    spawn_mode: str = "window"
    pane_window: str = "cao-agents"
    pane_layout: str = "tiled"
    keep_finished: KeepFinishedConfig = Field(default_factory=KeepFinishedConfig)
    idle_timeout: IdleTimeoutConfig = Field(default_factory=IdleTimeoutConfig)


class AppsConfig(BaseModel):
    enabled: bool = False
    static_dir: Optional[str] = None


class ActConfig(BaseModel):
    """``act``: checks of outward actions (``cao act``)."""

    enabled: bool = False


class TelemetryConfig(BaseModel):
    """``telemetry``: the CLIs' own telemetry in one local file (docs/telemetry.md)."""

    enabled: bool = False


class DataFoundationSpawnEdgesConfig(BaseModel):
    """``data_foundation.spawn_edges``: lineage retention (rows are always written)."""

    retention_days: int = 90


class DataFoundationUsageConfig(BaseModel):
    """``data_foundation.usage``: token counts read from provider transcripts."""

    retention_days: int = 90
    # 0 turns reading off.
    poll_seconds: int = 30


class DataFoundationConfig(BaseModel):
    spawn_edges: DataFoundationSpawnEdgesConfig = Field(
        default_factory=DataFoundationSpawnEdgesConfig
    )
    usage: DataFoundationUsageConfig = Field(default_factory=DataFoundationUsageConfig)


class NetworkConfig(BaseModel):
    """env-var only; settings.json values are not yet honored.

    ``constants.py`` builds ``CORS_ORIGINS``/``ALLOWED_HOSTS``/``WS_ALLOWED_CLIENTS``
    as module-level lists at import time and Starlette's CORS/TrustedHost
    middleware are instantiated once, holding a reference to those exact list
    objects (``add_local_cors_origins`` relies on this — see constants.py).
    Rewiring them through ConfigService would require either mutating those
    lists after settings.json changes (no invalidation mechanism exists yet)
    or restructuring the middleware wiring — out of scope for this PR. Only
    the ``CAO_ALLOWED_HOSTS``/``CAO_CORS_ORIGINS``/``CAO_WS_ALLOWED_CLIENTS``/
    ``CAO_WS_ALLOWED_ORIGINS`` env vars are read (in ``constants.py``, not
    through this schema).
    """

    allowed_hosts: List[str] = Field(default_factory=list)
    cors_origins: List[str] = Field(default_factory=list)
    ws_allowed_clients: List[str] = Field(default_factory=list)
    ws_allowed_origins: List[str] = Field(default_factory=list)


class AuthConfig(BaseModel):
    """env-var only; settings.json values are not yet honored.

    ``security/auth.py`` is the actual authentication *enforcement* boundary
    (not a UX gate) and is kept on direct ``os.getenv`` reads to avoid
    changing security-critical resolution behavior in this PR. See the
    "Config note" in that module's docstring.
    """

    jwks_uri: str = ""
    audience: str = ""
    issuer: str = ""


class LoggingConfig(BaseModel):
    level: str = "INFO"


class CAOConfig(BaseModel):
    """The full unified schema. See issue #357."""

    agents: AgentsConfig = Field(default_factory=AgentsConfig)
    skills: SkillsConfig = Field(default_factory=SkillsConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    terminal: TerminalConfig = Field(default_factory=TerminalConfig)
    apps: AppsConfig = Field(default_factory=AppsConfig)
    act: ActConfig = Field(default_factory=ActConfig)
    telemetry: TelemetryConfig = Field(default_factory=TelemetryConfig)
    data_foundation: DataFoundationConfig = Field(default_factory=DataFoundationConfig)
    network: NetworkConfig = Field(default_factory=NetworkConfig)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)


# Deprecated second surface. Read once for migration, then ignored.
LEGACY_CONFIG_FILE = CAO_HOME_DIR / "config.json"

# Dotted schema path -> on-disk key path, for the two sections whose
# settings_service-managed keys predate the nested "agents"/"skills"
# schema and are stored flat. Every other section (server, memory,
# terminal, apps, auth, network, logging) nests 1:1 with its dotted path.
_LEGACY_KEY_MAP: Dict[str, Tuple[str, ...]] = {
    "agents.dirs": ("agent_dirs",),
    "agents.extra_dirs": ("extra_agent_dirs",),
    "agents.disabled_dirs": ("disabled_agent_dirs",),
    "agents.roles": ("roles",),
    "skills.extra_dirs": ("extra_skill_dirs",),
}

# Built-in defaults for the sections this module owns directly (terminal,
# apps, auth, network, logging). Agents/skills/server/memory defaults live in
# settings_service, which this module delegates to for those sections.
_OWNED_DEFAULTS: Dict[str, Any] = {
    "terminal.backend": "tmux",
    "terminal.herdr_session": "cao",
    "terminal.herdr_auto_start": True,
    "terminal.herdr_app_session": "cao",
    "terminal.spawn_mode": "window",
    "terminal.pane_window": "cao-agents",
    "terminal.pane_layout": "tiled",
    # #1225 phase 1: the four keys of the keep-finished block, defaults shown.
    "terminal.keep_finished.enabled": False,
    "terminal.keep_finished.idle_window_minutes": 60,
    "terminal.keep_finished.max_per_session": 5,
    "terminal.keep_finished.on_cap": "teardown_oldest",
    # #89: the idle-timeout sweep, off by default.
    "terminal.idle_timeout.enabled": False,
    "terminal.idle_timeout.idle_minutes": 60,
    "apps.enabled": False,
    "apps.static_dir": None,
    "act.enabled": False,
    "telemetry.enabled": False,
    "data_foundation.spawn_edges.retention_days": 90,
    "data_foundation.usage.retention_days": 90,
    "data_foundation.usage.poll_seconds": 30,
    "auth.jwks_uri": "",
    "auth.audience": "",
    "auth.issuer": "",
    "logging.level": "INFO",
    "network.allowed_hosts": [],
    "network.cors_origins": [],
    "network.ws_allowed_clients": [],
    "network.ws_allowed_origins": [],
}

# Env-var registry: every CAO_* var this schema recognizes, mapped to its
# config path, value type, and default. Backs both ``get()``'s env-precedence
# tier and the ``cao config list`` introspection view. Types: "str", "bool",
# "int", "float", "list" (comma-separated).
ENV_REGISTRY: Dict[str, Tuple[str, str, Any]] = {
    "CAO_TERMINAL_BACKEND": ("terminal.backend", "str", "tmux"),
    "CAO_HERDR_SESSION": ("terminal.herdr_session", "str", "cao"),
    "CAO_HERDR_AUTO_START": ("terminal.herdr_auto_start", "bool", True),
    "CAO_HERDR_APP_SESSION": ("terminal.herdr_app_session", "str", "cao"),
    "CAO_TERMINAL_SPAWN_MODE": ("terminal.spawn_mode", "str", "window"),
    "CAO_TERMINAL_PANE_WINDOW": ("terminal.pane_window", "str", "cao-agents"),
    "CAO_TERMINAL_PANE_LAYOUT": ("terminal.pane_layout", "str", "tiled"),
    "CAO_MCP_APPS_ENABLED": ("apps.enabled", "bool", False),
    "CAO_MCP_APPS_STATIC_DIR": ("apps.static_dir", "str", None),
    "CAO_SPAWN_EDGES_RETENTION_DAYS": ("data_foundation.spawn_edges.retention_days", "int", 90),
    "CAO_USAGE_RETENTION_DAYS": ("data_foundation.usage.retention_days", "int", 90),
    "CAO_USAGE_POLL_SECONDS": ("data_foundation.usage.poll_seconds", "int", 30),
    "CAO_AUTH_JWKS_URI": ("auth.jwks_uri", "str", ""),
    "CAO_AUTH_AUDIENCE": ("auth.audience", "str", ""),
    "CAO_AUTH_ISSUER": ("auth.issuer", "str", ""),
    "CAO_LOG_LEVEL": ("logging.level", "str", "INFO"),
    "CAO_ALLOWED_HOSTS": ("network.allowed_hosts", "list", []),
    "CAO_CORS_ORIGINS": ("network.cors_origins", "list", []),
    "CAO_WS_ALLOWED_CLIENTS": ("network.ws_allowed_clients", "list", []),
    "CAO_WS_ALLOWED_ORIGINS": ("network.ws_allowed_origins", "list", []),
    "CAO_MEMORY_ENABLED": ("memory.enabled", "bool", True),
    "CAO_MEMORY_EXPLAIN_ENABLED": ("memory.explain_enabled", "bool", True),
    "CAO_MEMORY_NON_ACCESSING_INSPECTION": ("memory.non_accessing_inspection", "bool", True),
    "CAO_MEMORY_RECALL_V2_FIELDS": ("memory.recall.v2_fields", "bool", False),
    "CAO_MEMORY_LIFECYCLE_ENABLED": ("memory.lifecycle.enabled", "bool", False),
    "CAO_MEMORY_SUPERSEDE_AUTO": ("memory.supersede.auto", "bool", False),
    "CAO_MEMORY_ENTITIES_ENABLED": ("memory.entities.enabled", "bool", False),
    "CAO_MEMORY_RELATIONSHIPS_CONTENT_LINKS": (
        "memory.relationships.content_links",
        "bool",
        False,
    ),
    "CAO_MEMORY_LINT_ENABLED": ("memory.lint_enabled", "bool", True),
    "CAO_MEMORY_COMPILE_MODE": ("memory.compile_mode", "str", "llm"),
    "CAO_MEMORY_FLUSH_THRESHOLD": ("memory.flush_threshold", "float", 0.85),
    "CAO_MEMORY_VAULT_ENABLED": ("memory.vault.enabled", "bool", False),
    "CAO_MCP_REQUEST_TIMEOUT": ("server.mcp_request_timeout", "int", 30),
    "CAO_EVENT_BUS_MAX_QUEUE_SIZE": ("server.event_bus_max_queue_size", "int", 1024),
    "CAO_PROVIDER_INIT_TIMEOUT": ("server.provider_init_timeout", "int", 60),
    "CAO_STARTUP_PROMPT_HANDLER_TIMEOUT": (
        "server.startup_prompt_handler_timeout",
        "int",
        20,
    ),
    "CAO_STATE_BUFFER_MAX": ("server.state_buffer_max", "int", 32768),
}

# Reverse index: dotted path -> env var name, for get()'s env-precedence lookup.
_PATH_TO_ENV: Dict[str, str] = {path: env for env, (path, _, _) in ENV_REGISTRY.items()}

_migration_logged = False


def _coerce_env_value(raw: str, kind: str) -> Any:
    if kind == "bool":
        return raw.strip().lower() in ("1", "true", "yes")
    if kind == "int":
        return int(raw)
    if kind == "float":
        return float(raw)
    if kind == "list":
        return [item.strip() for item in raw.split(",") if item.strip()]
    return raw


def _get_nested(data: Dict[str, Any], keys: Tuple[str, ...]) -> Any:
    node: Any = data
    for key in keys:
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node


def _set_nested(data: Dict[str, Any], keys: Tuple[str, ...], value: Any) -> None:
    node = data
    for key in keys[:-1]:
        node = node.setdefault(key, {})
    node[keys[-1]] = value


def _settings_file() -> Path:
    """Return the unified settings file path.

    Delegates to ``settings_service.SETTINGS_FILE`` (rather than duplicating
    the constant) so both modules always agree on one path, including in
    tests that patch ``settings_service.SETTINGS_FILE``.
    """
    from cli_agent_orchestrator.services import settings_service

    return settings_service.SETTINGS_FILE


def _load_raw(*, strict: bool = False) -> Dict[str, Any]:
    """Load the unified settings file, migrating legacy config.json in place.

    On first run after upgrading, if a legacy ``config.json`` exists and the
    unified file has no ``terminal`` section yet, its ``terminal_backend`` /
    ``herdr_session`` keys are copied into ``settings.json`` under
    ``terminal`` and the move is logged. ``config.json`` itself is left on
    disk (untouched) but is no longer read once migrated.

    Publication uses the same target-derived lock and atomic replace as
    ``settings_service._save``. The read and write are still separate
    operations, so a concurrent ``set()`` from a second process during
    migration could be lost.

    With ``strict`` the loader raises ``SettingsUnreadableError`` when
    settings.json is PRESENT but cannot be read or parsed, instead of
    answering ``{}``. Writers must pass it (GH #737): the lenient answer is
    indistinguishable from "no settings yet", so a caller that mutates it and
    saves publishes an empty file over the user's real one. ``strict`` still
    merges the legacy migration into the returned dict (so a strict writer's
    own publish carries it forward under the same lock), but does not persist
    it itself — persisting a partial ``terminal`` object independently of a
    strict writer's own update would permanently block the migration (GH
    #737 follow-up).
    """
    global _migration_logged

    from cli_agent_orchestrator.services import settings_service

    settings_file = _settings_file()
    data: Dict[str, Any] = {}
    unreadable = False
    try:
        raw = settings_file.read_text()
    except FileNotFoundError:
        raw = None
    except (OSError, UnicodeDecodeError) as e:
        if strict:
            raise settings_service.SettingsUnreadableError(settings_file, e) from e
        logger.warning(f"Failed to read {settings_file}: {e}")
        raw, unreadable = None, True
    if raw is not None:
        try:
            loaded = json.loads(raw)
        except ValueError as e:
            if strict:
                raise settings_service.SettingsUnreadableError(settings_file, e) from e
            logger.warning(f"Failed to read {settings_file}: {e}")
            loaded, unreadable = None, True
        if isinstance(loaded, dict):
            data = loaded
        else:
            e2 = TypeError(f"expected a JSON object, got {type(loaded).__name__}")
            if strict:
                raise settings_service.SettingsUnreadableError(settings_file, e2)
            logger.warning(f"Failed to read {settings_file}: {e2}")
            unreadable = True

    # Never migrate on top of a file we could not read: the migration writes
    # (in non-strict mode) or merges into data a strict writer is about to
    # publish, and either way unknown content must not be silently discarded.
    # Reached only when the loader did not already raise above, so `data` is
    # a real parse result (or {}) and `unreadable` is False here.
    if not unreadable and "terminal" not in data and LEGACY_CONFIG_FILE.exists():
        try:
            legacy = json.loads(LEGACY_CONFIG_FILE.read_text())
        except Exception as e:
            logger.warning(f"Failed to read legacy {LEGACY_CONFIG_FILE}: {e}")
            legacy = {}
        if isinstance(legacy, dict) and legacy:
            terminal_section = {}
            if "terminal_backend" in legacy:
                terminal_section["backend"] = legacy["terminal_backend"]
            if "herdr_session" in legacy:
                terminal_section["herdr_session"] = legacy["herdr_session"]
            if terminal_section:
                data["terminal"] = terminal_section
                # In strict mode (called from _mutate_raw's compute), the
                # merged data is persisted by the enclosing writer's own
                # publish under the same lock — persisting it here too would
                # be a second, independent write to the same file.
                if not strict:
                    _save_raw(data)
                if not _migration_logged:
                    logger.info(
                        f"Migrated legacy {LEGACY_CONFIG_FILE} into {settings_file} "
                        "under the 'terminal' key. config.json is deprecated; "
                        "this migration runs once."
                    )
                    _migration_logged = True
    return data


def _save_raw(data: Dict[str, Any]) -> None:
    """Write the unified settings file.

    Same writer, same lock and same 0600 mode as ``settings_service._save``:
    ``cao config set`` is the second writer of ``settings.json`` (every key the
    settings service does not own, e.g. ``terminal.backend``), so it must give
    the same guarantees. The file is published atomically and private, a
    symlink planted at the path is replaced rather than followed, and the two
    writers serialize on the one lock instead of clobbering each other.
    """
    settings_file = _settings_file()
    settings_file.parent.mkdir(parents=True, exist_ok=True)
    locked_atomic_write(settings_file, json.dumps(data, indent=2), mode=0o600)


def _mutate_raw(update: Callable[[Dict[str, Any]], None]) -> None:
    """Fail-closed, locked read-modify-write of the unified settings file.

    The ``_load_raw`` / mutate / ``_save_raw`` pair this replaces destroyed
    data (GH #737): a settings.json with a single trailing comma loaded as
    ``{}``, ``cao config set logging.level INFO`` added its one key to that,
    and ``_save_raw`` published a four-line file over the user's. The load and
    the save also took the lock separately, so two concurrent setters each
    published their own view and the later one won whole.

    ``update`` mutates the parsed settings in place while the lock is held.
    An absent file still starts from ``{}``; a present-but-unreadable one
    raises ``settings_service.SettingsUnreadableError`` before ``update``
    runs, leaving the file byte-identical.
    """
    from cli_agent_orchestrator.services import settings_service

    settings_file = _settings_file()

    def compute(_existing: str) -> str:
        # Re-read strictly rather than parsing ``_existing``: the helper hands
        # us "" for both absent and unreadable, which is the distinction that
        # has to fail closed here.
        data = _load_raw(strict=True)
        update(data)
        return json.dumps(data, indent=2)

    try:
        locked_atomic_rewrite(settings_file, compute, mode=0o600)
    except (OSError, UnicodeDecodeError) as e:
        # locked_atomic_rewrite reads the file before calling compute, so
        # undecodable bytes or OS-level read failures (permission denied,
        # the path being a directory, ...) surface from there, ahead of our
        # strict read.
        raise settings_service.SettingsUnreadableError(settings_file, e) from e


def apply_plan(before: Dict[str, Optional[str]], changes: Dict[str, Any]) -> None:
    """Write a confirmed setup plan (#1648) in one publish, or refuse and leave the file alone.

    Under the lock, the plan's keys must still read as the person saw them. Others are kept.
    """
    settings_file = _settings_file()

    def compute(_existing: str) -> str:
        settings = workplace_plan.read_settings(settings_file)
        if workplace_plan.values(settings) != before:
            raise workplace_plan.SettingsRefused("the settings changed after the plan was shown")
        return json.dumps(workplace_plan.with_changes(settings, changes), indent=2)

    if changes:
        locked_atomic_rewrite(settings_file, compute, mode=0o600)
    else:
        compute("")


def _get_from_file(path: str) -> Any:
    """Resolve a dotted path from the unified file, honoring legacy flat keys."""
    data = _load_raw()
    keys = _LEGACY_KEY_MAP.get(path)
    if keys is not None:
        return _get_nested(data, keys)
    return _get_nested(data, tuple(path.split(".")))


def _roles_in_effect(data: Dict[str, Any]) -> Any:
    """Return the custom roles that settings ``data`` defines, nested format first."""
    # Nested format: {"agents": {"roles": {...}}}
    nested = data.get("agents", {})
    if isinstance(nested, dict) and isinstance(nested.get("roles"), dict):
        return nested["roles"]
    # Legacy flat format: {"roles": {...}}
    return data.get("roles", {})


def _get_owned_section(path: str, default: Any) -> Any:
    """Delegate reads for agents/skills/server/memory to settings_service."""
    from cli_agent_orchestrator.services import settings_service

    section, _, key = path.partition(".")
    if path == "agents.dirs":
        return settings_service.get_agent_dirs()
    if path == "agents.extra_dirs":
        return settings_service.get_extra_agent_dirs()
    if path == "agents.disabled_dirs":
        return settings_service.get_disabled_agent_dirs()
    if path == "agents.roles":
        return _roles_in_effect(settings_service._load())
    if path == "skills.extra_dirs":
        return settings_service.get_extra_skill_dirs()
    if section == "server":
        return settings_service.get_server_settings().get(key, default)
    if section == "memory":
        if key == "briefing.enabled":
            return settings_service.is_memory_briefing_enabled()
        if key == "role_family.enabled":
            return settings_service.is_memory_role_family_enabled()
        if key == "receipt.enabled":
            return settings_service.is_memory_receipt_enabled()
        if key == "store_scope_feedback.enabled":
            return settings_service.is_memory_store_scope_feedback_enabled()
        if key == "store_similar.enabled":
            return settings_service.is_memory_store_similar_enabled()
        if key == "usage_receipt.enabled":
            return settings_service.is_memory_usage_receipt_enabled()
        if key == "lifecycle.enabled":
            return settings_service.is_memory_lifecycle_enabled()
        if key == "parser.lenient":
            return settings_service.is_memory_parser_lenient()
        if key.startswith("injection."):
            injection_key = key.split(".", 1)[1]
            if injection_key in _INJECTION_V2_DEFAULTS:
                return settings_service.get_memory_injection_v2_settings()[injection_key]
            if injection_key not in settings_service.MEMORY_INJECTION_DEFAULTS:
                raise KeyError(path)
            injection = settings_service.get_memory_settings().get("injection", {})
            injection_default = settings_service.MEMORY_INJECTION_DEFAULTS[injection_key]
            return (
                injection.get(injection_key, injection_default)
                if isinstance(injection, dict)
                else injection_default
            )
        if key == "recall.v2_fields":
            return settings_service.is_memory_recall_v2_fields_enabled()
        if key == "relationships.content_links":
            return settings_service.is_memory_content_links_enabled()
        if key == "supersede.auto":
            return settings_service.is_memory_auto_supersede_enabled()
        if key == "entities.enabled":
            entities = settings_service.get_memory_settings().get("entities", {})
            return entities.get("enabled") is True if isinstance(entities, dict) else False
        if key == "ranking.default_sort":
            ranking = settings_service.get_memory_settings().get("ranking", {})
            return ranking.get("default_sort", default) if isinstance(ranking, dict) else default
        if key == "dream.retention_days":
            dream = settings_service.get_memory_settings().get("dream", {})
            return dream.get("retention_days", 7) if isinstance(dream, dict) else 7
        if key == "enabled":
            return settings_service.is_memory_enabled()
        if key == "lint_enabled":
            return settings_service.is_memory_lint_enabled()
        if key == "compile_mode":
            return settings_service.get_compile_mode()
        if key == "compile_timeout_s":
            return settings_service.get_compile_timeout_s()
        return settings_service.get_memory_settings().get(key, default)
    raise KeyError(path)


_OWNED_SECTIONS = frozenset({"agents", "skills", "server", "memory"})


def _get_value(path: str, default: Any = None, override: Optional[Any] = None) -> Any:
    """Resolve a config value: CLI-flag override > env var > file > default.

    ``path`` is a dotted schema path, e.g. ``"terminal.backend"`` or
    ``"apps.enabled"``. ``override`` represents an explicit CLI-flag value
    from the caller (e.g. ``cao-server --terminal herdr``) and, when not
    ``None``, always wins.
    """
    if override is not None:
        return override

    if path in {
        "memory.explain_enabled",
        "memory.non_accessing_inspection",
        "memory.lifecycle.enabled",
    }:
        from cli_agent_orchestrator.services import settings_service

        helpers = {
            "memory.explain_enabled": settings_service.is_memory_explain_enabled,
            "memory.non_accessing_inspection": settings_service.is_non_accessing_inspection_enabled,
            "memory.lifecycle.enabled": settings_service.is_memory_lifecycle_enabled,
        }
        return helpers[path]()

    if path == "memory.lint_enabled":
        from cli_agent_orchestrator.services import settings_service

        return settings_service.is_memory_lint_enabled()
    if path == "memory.supersede.auto":
        from cli_agent_orchestrator.services import settings_service

        return settings_service.is_memory_auto_supersede_enabled()
    if path == "memory.entities.enabled":
        from cli_agent_orchestrator.services import settings_service

        entities = settings_service.get_memory_settings().get("entities", {})
        return entities.get("enabled") is True if isinstance(entities, dict) else False
    if path == "memory.vault" or path == "memory.vault.enabled":
        from cli_agent_orchestrator.services import settings_service

        try:
            vault = settings_service.get_vault_config(canonicalize=False)
        except ValueError as exc:
            logger.warning("Invalid vault configuration disabled for config lookup: %s", exc)
            vault = VaultConfig()
        return vault.model_dump(mode="json") if path == "memory.vault" else vault.enabled

    env_name = _PATH_TO_ENV.get(path)
    if env_name is not None:
        import os

        raw = os.environ.get(env_name)
        if raw is not None and raw != "":
            _, kind, _ = ENV_REGISTRY[env_name]
            try:
                return _coerce_env_value(raw, kind)
            except ValueError:
                logger.warning(
                    f"Ignoring invalid {env_name}={raw!r} for {path}; using file/default"
                )

    section = path.split(".", 1)[0]
    if section in _OWNED_SECTIONS:
        try:
            value = _get_owned_section(path, default)
        except KeyError:
            value = None
        return value if value is not None else default

    file_value = _get_from_file(path)
    if file_value is not None:
        return file_value
    return _OWNED_DEFAULTS.get(path, default)


def _set_value(path: str, value: Any) -> Any:
    """Persist a config value under its dotted schema path.

    Agents/skills sections route through settings_service's existing
    setters (preserving their validation); all other sections write
    directly into the unified file's nested structure.
    """
    from cli_agent_orchestrator.services import settings_service

    # The setters below walk their argument, so one path would be saved one character at a time.
    if path in ("agents.extra_dirs", "agents.disabled_dirs", "skills.extra_dirs") and not (
        isinstance(value, list) and all(isinstance(item, str) for item in value)
    ):
        raise ValueError(f"{path} must be a JSON list of paths")
    # These are stored as given: a bad shape would only fail, or be ignored, when read back.
    if path == "agents.dirs" and not (
        isinstance(value, dict) and all(isinstance(item, str) for item in value.values())
    ):
        raise ValueError("agents.dirs must be a JSON object of provider to path")
    if path.startswith("agents.dirs.") and not isinstance(value, str):
        raise ValueError(f"{path} must be a path")
    if path == "agents.extra_dirs":
        return settings_service.set_extra_agent_dirs(value)
    if path == "agents.disabled_dirs":
        return settings_service.set_disabled_agent_dirs(value)
    if path == "skills.extra_dirs":
        return settings_service.set_extra_skill_dirs(value)
    if path.startswith("agents.dirs."):
        provider = path.split(".", 2)[2]
        return settings_service.set_agent_dirs({provider: value})
    if path == "agents.roles" or path.startswith("agents.roles."):
        # Write both nested and flat for backward compat
        roles: Any = {}
        dropped: Dict[str, Any] = {}

        def update_roles(data: Dict[str, Any]) -> None:
            nonlocal roles, dropped
            if path == "agents.roles":
                roles = value
            else:
                role_name = path.split(".", 2)[2]
                # Start from the roles that are read back, or this write drops them.
                current = _roles_in_effect(data)
                roles = dict(current) if isinstance(current, dict) else {}
                roles[role_name] = value
                flat = data.get("roles")
                if isinstance(flat, dict):
                    dropped = {
                        name: tools
                        for name, tools in flat.items()
                        if name != role_name and roles.get(name) != tools
                    }
            # Nested format
            agents_section = data.get("agents", {})
            if not isinstance(agents_section, dict):
                agents_section = {}
            agents_section["roles"] = roles
            data["agents"] = agents_section
            # Flat format
            data["roles"] = roles

        _mutate_raw(update_roles)
        if dropped:
            logger.warning(
                "The top-level 'roles' in settings.json had definitions that were not in effect, "
                "because 'agents.roles' is used instead. They are now removed: %s. To use one, "
                "set it again: cao config set agents.roles.<name> '<tools>'",
                json.dumps(dropped),
            )
        return roles
    if path.startswith("memory."):
        key = path.split(".", 1)[1]
        return settings_service.set_memory_setting(key, value)
    if (
        path == "terminal"
        or path.startswith(settings_service.KEEP_FINISHED_SETTING)
        or path.startswith(settings_service.IDLE_TIMEOUT_SETTING)
    ):
        return _set_validated_terminal_value(path, value)
    if path.startswith("data_foundation"):
        _check_data_foundation_value(path, value)
    if path.split(".")[0] == "act" and (path != "act.enabled" or not isinstance(value, bool)):
        raise ValueError("act has one setting: act.enabled, true or false")
    if path.split(".")[0] == "telemetry" and (
        path != "telemetry.enabled" or not isinstance(value, bool)
    ):
        raise ValueError("telemetry has one setting: telemetry.enabled, true or false")

    section, _, key = path.partition(".")
    if section == "server" and key in SERVER_CONTEXT_DEFAULTS:
        validate_context_value(key, value, path)
    keys = _LEGACY_KEY_MAP.get(path, tuple(path.split(".")))
    _mutate_raw(lambda data: _set_nested(data, keys, value))
    return value


def _check_data_foundation_value(path: str, value: Any) -> None:
    """Refuse a bad ``data_foundation.*`` value before anything is written."""
    zero_means = {
        "data_foundation.spawn_edges.retention_days": "keeps rows forever",
        "data_foundation.usage.retention_days": "keeps rows forever",
        "data_foundation.usage.poll_seconds": "turns reading off",
    }
    if path in zero_means:
        # bool is an int subclass -- reject it so True/False can't pass as 1/0.
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{path} must be an int >= 0 (0 {zero_means[path]})")
        return
    raise ValueError(f"Unknown data_foundation setting: {path}")


def _data_foundation_config() -> DataFoundationConfig:
    """The resolved block; an invalid value reads as its default."""
    from cli_agent_orchestrator.services.data_foundation import (
        spawn_edges_retention_days,
        usage_poll_seconds,
        usage_retention_days,
    )

    return DataFoundationConfig(
        spawn_edges=DataFoundationSpawnEdgesConfig(retention_days=spawn_edges_retention_days()),
        usage=DataFoundationUsageConfig(
            retention_days=usage_retention_days(), poll_seconds=usage_poll_seconds()
        ),
    )


def _set_validated_terminal_value(path: str, value: Any) -> Any:
    """Write a ``terminal`` value only if the validated block it touches stays valid.

    ``terminal.keep_finished`` (#1225) and ``terminal.idle_timeout`` (#89) are checked
    as they WOULD be after the write, under the settings lock. Only the block that
    ``path`` names is checked (both for ``terminal`` itself), so a bad value already in
    one block never stops a write to the other. A bad value raises
    ``KeepFinishedSettingsError`` or ``IdleTimeoutSettingsError`` before anything is
    published: ``cao config set`` then exits non-zero with the reason and the file
    is unchanged (#1225: refuse bad values with a clear message).
    """
    from cli_agent_orchestrator.services import settings_service

    keys = tuple(path.split("."))

    def update(data: Dict[str, Any]) -> None:
        _set_nested(data, keys, value)
        terminal = data.get("terminal")
        if not isinstance(terminal, dict):
            raise settings_service.KeepFinishedSettingsError("terminal must be an object")
        if not path.startswith(settings_service.IDLE_TIMEOUT_SETTING):
            settings_service.parse_keep_finished_block(terminal.get("keep_finished"))
        if not path.startswith(settings_service.KEEP_FINISHED_SETTING):
            settings_service.parse_idle_timeout_block(terminal.get("idle_timeout"))

    _mutate_raw(update)
    return value


_ALL_PATHS = sorted(
    set(_PATH_TO_ENV.keys())
    | {f"server.{key}" for key in SERVER_CONTEXT_DEFAULTS}
    | {f"memory.injection.{key}" for key in settings_service.MEMORY_INJECTION_DEFAULTS}
    | {f"memory.injection.{key}" for key in _INJECTION_V2_DEFAULTS}
    | {
        "agents.dirs",
        "agents.extra_dirs",
        "agents.disabled_dirs",
        "agents.roles",
        "skills.extra_dirs",
        "server.mcp_request_timeout",
        "server.event_bus_max_queue_size",
        "server.provider_init_timeout",
        "server.startup_prompt_handler_timeout",
        "memory.enabled",
        "memory.briefing.enabled",
        "memory.role_family.enabled",
        "memory.receipt.enabled",
        "memory.store_scope_feedback.enabled",
        "memory.store_similar.enabled",
        "memory.usage_receipt.enabled",
        "memory.lint_enabled",
        "memory.compile_mode",
        "memory.flush_threshold",
        "memory.compile_timeout_s",
        "memory.parser.lenient",
        "memory.recall.v2_fields",
        "memory.relationships.content_links",
        "memory.supersede.auto",
        "memory.entities.enabled",
        "memory.ranking.default_sort",
        "memory.dream.retention_days",
        "memory.vault",
        "terminal.keep_finished.enabled",
        "terminal.keep_finished.idle_window_minutes",
        "terminal.keep_finished.max_per_session",
        "terminal.keep_finished.on_cap",
        "terminal.idle_timeout.enabled",
        "terminal.idle_timeout.idle_minutes",
        "act.enabled",
        "telemetry.enabled",
    }
)


def _keep_finished_config() -> KeepFinishedConfig:
    """The resolved keep-finished block; an invalid one reads as off, as the server does."""
    from cli_agent_orchestrator.services import settings_service

    try:
        return KeepFinishedConfig(**settings_service.get_keep_finished_settings()._asdict())
    except settings_service.KeepFinishedSettingsError as exc:
        logger.warning("%s; keeping finished agents is off until it is fixed", exc)
        return KeepFinishedConfig()


def _idle_timeout_config() -> IdleTimeoutConfig:
    """The resolved idle-timeout block; an invalid one reads as off, as the server does."""
    from cli_agent_orchestrator.services import settings_service

    try:
        return IdleTimeoutConfig(**settings_service.get_idle_timeout_settings()._asdict())
    except settings_service.IdleTimeoutSettingsError as exc:
        logger.warning("%s; closing idle agents is off until it is fixed", exc)
        return IdleTimeoutConfig()


class ConfigService:
    """Single reader/writer for CAO's unified configuration.

    Stateless — every method re-resolves from env/file on each call (settings
    files are small and infrequently read; see ``settings_service.get_server_settings``
    for the one hot-path that still caches on mtime).
    """

    @staticmethod
    def get(path: str, default: Any = None, override: Optional[Any] = None) -> Any:
        """Resolve ``path`` via CLI override > CAO_* env var > file > default."""
        return _get_value(path, default=default, override=override)

    @staticmethod
    def set(path: str, value: Any) -> Any:
        """Persist ``value`` at dotted schema ``path`` in the unified settings file."""
        return _set_value(path, value)

    @staticmethod
    def path() -> Path:
        """Return the absolute path to the unified settings file."""
        return _settings_file()

    @staticmethod
    def list_all() -> Dict[str, Any]:
        """Return every known config path resolved to its effective value.

        Reflects the same precedence ``get()`` uses (env beats file beats
        default). Intended for ``cao config list`` and debugging.
        """
        values = {
            path: _get_value(path)
            for path in _ALL_PATHS
            if path not in {"memory.vault", "memory.vault.enabled"}
        }
        vault = _get_value("memory.vault")
        values["memory.vault"] = vault
        values["memory.vault.enabled"] = vault["enabled"]
        return values

    @staticmethod
    def get_config() -> CAOConfig:
        """Assemble and validate the full typed config from resolved values."""
        from cli_agent_orchestrator.services import settings_service

        entities = settings_service.get_memory_settings().get("entities", {})
        entities = entities if isinstance(entities, dict) else {}
        return CAOConfig(
            agents=AgentsConfig(
                dirs=_get_value("agents.dirs", default={}),
                extra_dirs=_get_value("agents.extra_dirs", default=[]),
                disabled_dirs=_get_value("agents.disabled_dirs", default=[]),
                roles=_get_value("agents.roles", default={}),
            ),
            skills=SkillsConfig(extra_dirs=_get_value("skills.extra_dirs", default=[])),
            server=ServerConfig(
                mcp_request_timeout=_get_value("server.mcp_request_timeout", default=30),
                event_bus_max_queue_size=_get_value(
                    "server.event_bus_max_queue_size", default=1024
                ),
                provider_init_timeout=_get_value("server.provider_init_timeout", default=60),
                claude_prompt_cache_ttl=_get_value("server.claude_prompt_cache_ttl"),
                claude_auto_compact_tokens=_get_value("server.claude_auto_compact_tokens"),
                codex_auto_compact_tokens=_get_value("server.codex_auto_compact_tokens"),
                startup_prompt_handler_timeout=_get_value(
                    "server.startup_prompt_handler_timeout", default=20
                ),
            ),
            memory=MemoryConfig(
                enabled=_get_value("memory.enabled", default=True),
                receipt={"enabled": settings_service.is_memory_receipt_enabled()},
                store_scope_feedback={
                    "enabled": settings_service.is_memory_store_scope_feedback_enabled()
                },
                store_similar={"enabled": settings_service.is_memory_store_similar_enabled()},
                usage_receipt={"enabled": settings_service.is_memory_usage_receipt_enabled()},
                explain_enabled=settings_service.is_memory_explain_enabled(),
                non_accessing_inspection=settings_service.is_non_accessing_inspection_enabled(),
                parser=MemoryParserConfig(lenient=settings_service.is_memory_parser_lenient()),
                recall=RecallConfig(
                    v2_fields=settings_service.is_memory_recall_v2_fields_enabled()
                ),
                relationships=RelationshipsConfig(
                    content_links=settings_service.is_memory_content_links_enabled()
                ),
                supersede=SupersedeConfig(auto=settings_service.is_memory_auto_supersede_enabled()),
                entities={**entities, "enabled": entities.get("enabled") is True},
                lifecycle=LifecycleConfig(enabled=settings_service.is_memory_lifecycle_enabled()),
                injection=InjectionConfig(
                    **{
                        key: _get_value(f"memory.injection.{key}", default=default)
                        for key, default in (
                            settings_service.MEMORY_INJECTION_DEFAULTS | _INJECTION_V2_DEFAULTS
                        ).items()
                    }
                ),
                ranking=RankingConfig(
                    default_sort=_get_value("memory.ranking.default_sort", default="recency")
                ),
                dream=DreamConfig(
                    retention_days=_get_value("memory.dream.retention_days", default=7)
                ),
                lint_enabled=_get_value("memory.lint_enabled", default=True),
                compile_mode=_get_value("memory.compile_mode", default="llm"),
                flush_threshold=_get_value("memory.flush_threshold", default=0.85),
                compile_timeout_s=_get_value("memory.compile_timeout_s", default=120.0),
                vault=_get_value("memory.vault", default={}),
            ),
            terminal=TerminalConfig(
                backend=_get_value("terminal.backend", default="tmux"),
                herdr_session=_get_value("terminal.herdr_session", default="cao"),
                herdr_auto_start=_get_value("terminal.herdr_auto_start", default=True),
                herdr_app_session=_get_value("terminal.herdr_app_session", default="cao"),
                spawn_mode=_get_value("terminal.spawn_mode", default="window"),
                pane_window=_get_value("terminal.pane_window", default="cao-agents"),
                pane_layout=_get_value("terminal.pane_layout", default="tiled"),
                keep_finished=_keep_finished_config(),
                idle_timeout=_idle_timeout_config(),
            ),
            apps=AppsConfig(
                enabled=_get_value("apps.enabled", default=False),
                static_dir=_get_value("apps.static_dir", default=None),
            ),
            act=ActConfig(enabled=_get_value("act.enabled") is True),
            telemetry=TelemetryConfig(enabled=_get_value("telemetry.enabled") is True),
            data_foundation=_data_foundation_config(),
            network=NetworkConfig(
                allowed_hosts=_get_value("network.allowed_hosts", default=[]),
                cors_origins=_get_value("network.cors_origins", default=[]),
                ws_allowed_clients=_get_value("network.ws_allowed_clients", default=[]),
            ),
            auth=AuthConfig(
                jwks_uri=_get_value("auth.jwks_uri", default=""),
                audience=_get_value("auth.audience", default=""),
                issuer=_get_value("auth.issuer", default=""),
            ),
            logging=LoggingConfig(level=_get_value("logging.level", default="INFO")),
        )
