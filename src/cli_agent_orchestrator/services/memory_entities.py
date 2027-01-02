"""Rebuildable entity mentions derived from native memory topics."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import defaultdict
from typing import Any, Optional

from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from cli_agent_orchestrator.clients.schema_migrations import (
    late_table_version,
    owned_memory_mentions_ddl,
)
from cli_agent_orchestrator.constants import MCP_REQUEST_TIMEOUT

KINDS = frozenset({"host", "repo", "tool", "pr", "issue", "person", "role", "episode"})
_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}(?:/[a-z0-9][a-z0-9._-]{0,63})?")
_QUALIFIER = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_REFERENCE = re.compile(r"\b(PR|issue)\s+#([0-9]{1,18})\b", re.IGNORECASE)
_HEADER_TAGS = re.compile(r"^<!-- id: .*? \| tags: (.*?) -->$", re.MULTILINE)
_MAX_MENTIONS = 64
_MAP_SCAN_TIMEOUT = MCP_REQUEST_TIMEOUT - 5
logger = logging.getLogger(__name__)
_warned_alias_configs: set[str] = set()
_warned_invalid_rows: set[str] = set()


def parse_entity_id(value: str) -> tuple[str, str]:
    if not isinstance(value, str) or len(value) > 145 or ":" not in value:
        raise ValueError("invalid entity id")
    kind, name = value.split(":", 1)
    if kind not in KINDS or name != name.lower() or name.count("@") > 1:
        raise ValueError("invalid entity id")
    base, separator, qualifier = name.partition("@")
    if not _NAME.fullmatch(base) or ("/" in base and kind != "repo"):
        raise ValueError("invalid entity id")
    if separator and not _QUALIFIER.fullmatch(qualifier):
        raise ValueError("invalid entity id")
    if kind in {"pr", "issue"} and (not base.isascii() or not base.isdecimal() or separator):
        raise ValueError("invalid entity id")
    return kind, str(int(base)) if kind in {"pr", "issue"} else name


def _valid_projection_id(entity_id: str) -> bool:
    try:
        parse_entity_id(entity_id)
    except (ValueError, TypeError):
        if entity_id not in _warned_invalid_rows:
            _warned_invalid_rows.add(entity_id)
            logger.warning("invalid memory entity projection row; skipping")
        return False
    return True


def configuration() -> tuple[bool, dict[str, str]]:
    from cli_agent_orchestrator.services.settings_service import get_memory_settings

    settings = get_memory_settings()
    if not settings.get("enabled", True):
        return False, {}
    config = settings.get("entities", {})
    if not isinstance(config, dict):
        return False, {}
    enabled = config.get("enabled") is True
    if not enabled:
        return False, {}
    aliases = config.get("aliases", {})
    try:
        if not isinstance(aliases, dict):
            raise ValueError("invalid entity aliases")
        for alias, canonical in aliases.items():
            alias_kind, alias_name = parse_entity_id(alias)
            canonical_kind, canonical_name = parse_entity_id(canonical)
            if (
                alias_kind != canonical_kind
                or alias != f"{alias_kind}:{alias_name}"
                or canonical != f"{canonical_kind}:{canonical_name}"
                or alias == canonical
            ):
                raise ValueError("invalid entity alias")
        for alias in aliases:
            visited = {alias}
            target = aliases[alias]
            while target in aliases:
                if target in visited:
                    raise ValueError("entity alias cycle")
                visited.add(target)
                target = aliases[target]
    except (ValueError, TypeError) as exc:
        bad_config = repr(aliases)
        if bad_config not in _warned_alias_configs:
            _warned_alias_configs.add(bad_config)
            logger.warning("entity aliases unavailable; disabling entities: %s", exc)
        return False, {}
    return True, aliases


def _canonical(entity_id: str, aliases: dict[str, str]) -> str:
    while entity_id in aliases:
        entity_id = aliases[entity_id]
    return entity_id


def extract_mentions(topic: str, aliases: dict[str, str]) -> dict[str, str]:
    from cli_agent_orchestrator.services.memory_content_links import see_also_sections

    header = _HEADER_TAGS.search(topic)
    tags = header.group(1).split(",") if header else []
    mentions: dict[str, str] = {}
    for tag in tags:
        if len(mentions) >= _MAX_MENTIONS:
            break
        value = tag.strip().lower()
        try:
            kind, name = parse_entity_id(value)
        except ValueError:
            continue
        mentions[_canonical(f"{kind}:{name}", aliases)] = "tag"
    lines = topic.splitlines()
    excluded = {
        line_number
        for start, end, _ in see_also_sections(lines)
        for line_number in range(start, end)
    }
    authored_text = "\n".join(line for index, line in enumerate(lines) if index not in excluded)
    title_index = next((index for index, line in enumerate(lines) if line.startswith("# ")), None)
    body_text = "\n".join(
        line
        for index, line in enumerate(lines)
        if index not in excluded
        and index != title_index
        and not line.startswith(("<!-- id: ", "<!-- memory-version: "))
    )
    for match in _REFERENCE.finditer(authored_text):
        if len(mentions) >= _MAX_MENTIONS:
            break
        kind = "pr" if match.group(1).lower() == "pr" else "issue"
        entity_id = f"{kind}:{int(match.group(2))}"
        mentions.setdefault(_canonical(entity_id, aliases), "content")
    for alias in sorted(aliases):
        if len(mentions) >= _MAX_MENTIONS:
            break
        alias_kind, alias_name = parse_entity_id(alias)
        if alias_kind != "host":
            continue
        pattern = rf"(?<![a-z0-9._-]){re.escape(alias_name)}(?![a-z0-9_-])(?!\.[a-z0-9])"
        if re.search(pattern, body_text, flags=re.IGNORECASE):
            mentions.setdefault(_canonical(alias, aliases), "content")
    return dict(list(mentions.items())[:_MAX_MENTIONS])


def ensure_tables(connection: Connection | Session) -> None:
    sql = connection.connection() if isinstance(connection, Session) else connection
    raw = sql.connection.driver_connection
    if raw is None:
        raise RuntimeError("Memory mentions require an open database connection")
    with late_table_version(raw, "memory_mentions") as version:
        if version is not None:
            ddl = (
                owned_memory_mentions_ddl(raw)
                if version >= 2
                else "CREATE TABLE IF NOT EXISTS memory_mentions ("
                "scope TEXT NOT NULL, scope_id TEXT NOT NULL, key TEXT NOT NULL, "
                "entity_id TEXT NOT NULL, origin TEXT NOT NULL, status TEXT NOT NULL, "
                "PRIMARY KEY (scope, scope_id, key, entity_id))"
            )
            sql.exec_driver_sql(ddl)
        sql.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_memory_mentions_entity ON memory_mentions(entity_id)"
        )


def _vault_mapped(scope: str, scope_id: Optional[str], vault_config: Any) -> bool:
    from cli_agent_orchestrator.services.vault.binding import VaultBinding, resolve

    return vault_config.enabled and isinstance(
        resolve(scope, scope_id, vault_config=vault_config), VaultBinding
    )


def sync_topic(engine: Any, scope: str, scope_id: Optional[str], key: str, topic: str) -> None:
    enabled, aliases = configuration()
    if not enabled:
        return
    from cli_agent_orchestrator.services.settings_service import get_vault_config

    mentions = (
        {}
        if _vault_mapped(scope, scope_id, get_vault_config())
        else extract_mentions(topic, aliases)
    )
    with engine.begin() as connection:
        ensure_tables(connection)
        connection.execute(
            text(
                "DELETE FROM memory_mentions WHERE scope=:scope AND scope_id=:scope_id AND key=:key"
            ),
            {"scope": scope, "scope_id": scope_id or "", "key": key},
        )
        for entity_id, origin in sorted(mentions.items()):
            connection.execute(
                text(
                    "INSERT INTO memory_mentions (scope, scope_id, key, entity_id, origin, status) "
                    "VALUES (:scope, :scope_id, :key, :entity_id, :origin, 'active')"
                ),
                {
                    "scope": scope,
                    "scope_id": scope_id or "",
                    "key": key,
                    "entity_id": entity_id,
                    "origin": origin,
                },
            )


def topic_has_mentions(engine: Any, scope: str, scope_id: Optional[str], key: str) -> bool:
    """Whether ``forget_topic`` would remove a row. Reads only: never creates the table."""
    enabled, _ = configuration()
    if not enabled:
        return False
    with engine.connect() as connection:
        if not inspect(connection).has_table("memory_mentions"):
            return False
        row = connection.execute(
            text(
                "SELECT 1 FROM memory_mentions "
                "WHERE scope=:scope AND scope_id=:scope_id AND key=:key LIMIT 1"
            ),
            {"scope": scope, "scope_id": scope_id or "", "key": key},
        ).first()
        return row is not None


def forget_topic(engine: Any, scope: str, scope_id: Optional[str], key: str) -> None:
    enabled, _ = configuration()
    if not enabled:
        return
    with engine.begin() as connection:
        ensure_tables(connection)
        connection.execute(
            text(
                "DELETE FROM memory_mentions WHERE scope=:scope AND scope_id=:scope_id AND key=:key"
            ),
            {"scope": scope, "scope_id": scope_id or "", "key": key},
        )


def rebuild(
    engine: Any,
    topics: list[tuple[str, Optional[str], str, str]],
    preserved: Optional[set[tuple[str, str, str]]] = None,
) -> None:
    enabled, aliases = configuration()
    if not enabled:
        return
    from cli_agent_orchestrator.services.settings_service import get_vault_config

    vault_config = get_vault_config()
    mapped_scopes: dict[tuple[str, Optional[str]], bool] = {}

    def mapped(scope: str, scope_id: Optional[str]) -> bool:
        identity = (scope, scope_id)
        if identity not in mapped_scopes:
            mapped_scopes[identity] = _vault_mapped(scope, scope_id, vault_config)
        return mapped_scopes[identity]

    extracted = [
        (scope, scope_id, key, extract_mentions(body, aliases))
        for scope, scope_id, key, body in topics
        if not mapped(scope, scope_id)
    ]
    with engine.begin() as connection:
        ensure_tables(connection)
        preserved_rows = []
        for preserved_scope, preserved_scope_id, preserved_key in preserved or ():
            preserved_rows.extend(
                connection.execute(
                    text(
                        "SELECT scope, scope_id, key, entity_id, origin, status FROM memory_mentions "
                        "WHERE scope=:scope AND scope_id=:scope_id AND key=:key"
                    ),
                    {
                        "scope": preserved_scope,
                        "scope_id": preserved_scope_id,
                        "key": preserved_key,
                    },
                ).all()
            )
        connection.execute(text("DELETE FROM memory_mentions"))
        for (
            preserved_scope,
            preserved_scope_id,
            preserved_key,
            entity_id,
            origin,
            status,
        ) in preserved_rows:
            if mapped(preserved_scope, preserved_scope_id or None) or not _valid_projection_id(
                entity_id
            ):
                continue
            connection.execute(
                text(
                    "INSERT INTO memory_mentions (scope, scope_id, key, entity_id, origin, status) "
                    "VALUES (:scope, :scope_id, :key, :entity_id, :origin, :status)"
                ),
                {
                    "scope": preserved_scope,
                    "scope_id": preserved_scope_id,
                    "key": preserved_key,
                    "entity_id": entity_id,
                    "origin": origin,
                    "status": status,
                },
            )
        for scope, scope_id, key, mentions in extracted:
            for entity_id, origin in sorted(mentions.items()):
                connection.execute(
                    text(
                        "INSERT INTO memory_mentions (scope, scope_id, key, entity_id, origin, status) "
                        "VALUES (:scope, :scope_id, :key, :entity_id, :origin, 'active')"
                    ),
                    {
                        "scope": scope,
                        "scope_id": scope_id or "",
                        "key": key,
                        "entity_id": entity_id,
                        "origin": origin,
                    },
                )


async def map_entities(
    service: Any,
    *,
    scope: Optional[str] = None,
    entity_id: Optional[str] = None,
    kind: Optional[str] = None,
    limit: int = 20,
    terminal_context: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    deadline = time.monotonic() + _MAP_SCAN_TIMEOUT
    return await asyncio.to_thread(
        _map_entities_sync,
        service,
        scope=scope,
        entity_id=entity_id,
        kind=kind,
        limit=limit,
        terminal_context=terminal_context,
        deadline=deadline,
    )


def _map_entities_sync(
    service: Any,
    *,
    scope: Optional[str],
    entity_id: Optional[str],
    kind: Optional[str],
    limit: int,
    terminal_context: Optional[dict[str, Any]],
    deadline: float,
) -> dict[str, Any]:
    enabled, aliases = configuration()
    if not enabled:
        return {"success": False, "disabled": True}
    from cli_agent_orchestrator.models.memory import MemoryScope

    if scope is not None and scope not in {member.value for member in MemoryScope}:
        raise ValueError("invalid scope")
    if kind is not None and kind not in KINDS:
        raise ValueError("invalid kind")
    if not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError("invalid limit")
    if entity_id is not None:
        parsed_kind, _ = parse_entity_id(entity_id)
        if kind is not None and parsed_kind != kind:
            raise ValueError("invalid kind")
        entity_id = _canonical(f"{parsed_kind}:{parse_entity_id(entity_id)[1]}", aliases)
    conditions = []
    parameters: dict[str, Any] = {}
    if scope is not None:
        conditions.append("m.scope=:scope")
        parameters["scope"] = scope
    if entity_id is not None:
        conditions.append("m.entity_id=:entity_id")
        parameters["entity_id"] = entity_id
    elif kind is not None:
        conditions.append("m.entity_id LIKE :kind_prefix")
        parameters["kind_prefix"] = f"{kind}:%"
    native_dirs, native_bindings, max_body_chars, vault_config = service._resolve_sources(
        None, terminal_context, scan_all=False
    )
    allowed_scopes = []
    if service.base_dir / "global" in native_dirs:
        allowed_scopes.append("m.scope='global'")
        private_ids = service._private_recall_scope_ids(terminal_context, False)
        for private_scope in ("session", "agent"):
            if private_scope not in private_ids:
                allowed_scopes.append(f"m.scope='{private_scope}'")
            elif private_ids[private_scope] is not None:
                allowed_scopes.append(
                    f"(m.scope='{private_scope}' AND m.scope_id=:{private_scope}_id)"
                )
                parameters[f"{private_scope}_id"] = private_ids[private_scope]
    if service.base_dir / "federated" in native_dirs:
        allowed_scopes.append("m.scope='federated'")
    project_dirs = [
        directory
        for directory in native_dirs
        if directory not in {service.base_dir / "global", service.base_dir / "federated"}
    ]
    for index, directory in enumerate(project_dirs):
        allowed_scopes.append(f"(m.scope='project' AND m.scope_id=:project_{index})")
        parameters[f"project_{index}"] = directory.name
    conditions.append("(" + " OR ".join(allowed_scopes) + ")" if allowed_scopes else "1=0")
    where_clause = " WHERE " + " AND ".join(conditions) if conditions else ""
    from cli_agent_orchestrator.services.settings_service import is_memory_lifecycle_enabled
    from cli_agent_orchestrator.services.vault.reader import (
        MEMORY_MANAGER_PROFILE,
        _resolve_injection_policy,
    )

    policy = _resolve_injection_policy(
        False, consumer="explicit_recall", terminal_id=(terminal_context or {}).get("terminal_id")
    )
    fast_policy = (
        vault_config is not None
        and not vault_config.enabled
        and not policy.is_curator
        and (terminal_context or {}).get("agent_profile") != MEMORY_MANAGER_PROFILE
        and not is_memory_lifecycle_enabled()
    )
    with service._get_db_session() as db:
        ensure_tables(db)
        try:
            receipts_empty = (
                db.execute(text("SELECT 1 FROM vault_migration_receipt LIMIT 1")).first() is None
            )
        except SQLAlchemyError:
            receipts_empty = False
        rows = (
            db.execute(
                text(
                    "SELECT m.scope, m.scope_id, m.key, m.entity_id, m.origin, m.status "
                    "FROM memory_mentions AS m"
                    + where_clause
                    + " ORDER BY m.scope, m.scope_id, m.key, m.entity_id"
                ),
                parameters,
            )
            .mappings()
            .all()
        )
    identities: dict[tuple[str, str, str], Any] = {}
    visible: list[dict[str, str]] = []
    index_cache: dict[Any, dict[str, list[dict]]] = {}
    source_cache: dict[Any, Any] = {
        None: (native_dirs, native_bindings, max_body_chars, vault_config)
    }
    native_identities: dict[str, set[tuple[str, str, str]]] = {}
    ambiguous_keys: dict[str, set[str]] = {}
    scanned_rows = 0
    for row in rows:
        if not (fast_policy and receipts_empty) and time.monotonic() >= deadline:
            break
        scanned_rows += 1
        if not _valid_projection_id(row["entity_id"]):
            continue
        if scope is not None and row["scope"] != scope:
            continue
        identity = (row["scope"], row["scope_id"], row["key"])
        if identity not in identities:
            read_fast = fast_policy and receipts_empty
            if read_fast:
                if row["scope"] not in native_identities:
                    search_dirs, bindings, max_body_chars, scoped_config = service._resolve_sources(
                        row["scope"], terminal_context, scan_all=False
                    )
                    source_cache[row["scope"]] = (
                        search_dirs,
                        bindings,
                        max_body_chars,
                        scoped_config,
                    )
                    if bindings:
                        fast_policy = False
                        read_fast = False
                    else:
                        available = set()
                        private_ids = service._private_recall_scope_ids(terminal_context, False)
                        for directory in search_dirs:
                            index_path = directory / "wiki" / "index.md"
                            if not index_path.exists():
                                continue
                            if index_path not in index_cache:
                                indexed: dict[str, list[dict]] = {}
                                for entry in service._parse_index(index_path):
                                    indexed.setdefault(entry["key"], []).append(entry)
                                index_cache[index_path] = indexed
                            for entries in index_cache[index_path].values():
                                for entry in entries:
                                    entry_scope_id = (
                                        directory.name
                                        if entry["scope"] == "project"
                                        else entry.get("scope_id")
                                    )
                                    if entry["scope"] == row[
                                        "scope"
                                    ] and service._private_scope_is_visible(
                                        entry["scope"], entry_scope_id, private_ids
                                    ):
                                        available.add(
                                            (entry["scope"], entry_scope_id or "", entry["key"])
                                        )
                        native_identities[row["scope"]] = available
                        key_scope_ids: dict[str, set[str]] = defaultdict(set)
                        for _, indexed_scope_id, indexed_key in available:
                            key_scope_ids[indexed_key].add(indexed_scope_id)
                        ambiguous_keys[row["scope"]] = {
                            indexed_key
                            for indexed_key, indexed_scope_ids in key_scope_ids.items()
                            if len(indexed_scope_ids) > 1
                        }
                if row["key"] in ambiguous_keys.get(row["scope"], ()):
                    read_fast = False
            if read_fast:
                candidate = (
                    service._load_related_memory(
                        row["key"],
                        row["scope"],
                        row["scope_id"] or None,
                        migration_receipts_empty=True,
                    )
                    if identity in native_identities.get(row["scope"], ())
                    else None
                )
            else:
                if time.monotonic() >= deadline:
                    scanned_rows -= 1
                    break
                candidate = asyncio.run(
                    service.read_exact_key(
                        row["key"],
                        scope=row["scope"],
                        scope_id=(
                            (row["scope_id"] or None)
                            if row["scope"] in {"session", "agent"}
                            else None
                        ),
                        terminal_context=terminal_context,
                        record_access=False,
                        index_cache=index_cache,
                        source_cache=source_cache,
                    )
                )
            identities[identity] = (
                candidate
                if candidate is not None
                and (candidate.scope, candidate.scope_id or "", candidate.key) == identity
                and getattr(candidate, "source_kind", None) == "native"
                and (
                    read_fast
                    or candidate.file_path
                    == str(service.get_wiki_path(row["scope"], row["scope_id"] or None, row["key"]))
                )
                else None
            )
        if identities[identity] is not None:
            visible.append(dict(row))
    if entity_id is not None:
        detail_mentions = [
            {
                "scope": row["scope"],
                "scope_id": row["scope_id"] or None,
                "key": row["key"],
                "hook": row["key"],
                "origin": row["origin"],
                "status": row["status"],
            }
            for row in visible
            if row["entity_id"] == entity_id
        ]
        if scanned_rows < len(rows):
            return {
                "success": True,
                "entity_id": entity_id,
                "mentions": detail_mentions[:limit],
                "mention_count": len(detail_mentions),
                "truncated": len(detail_mentions) > limit,
                "partial": True,
                "scanned_rows": scanned_rows,
                "total_rows": len(rows),
            }
        return (
            {
                "success": True,
                "entity_id": entity_id,
                "mentions": detail_mentions[:limit],
                "mention_count": len(detail_mentions),
                "truncated": len(detail_mentions) > limit,
            }
            if detail_mentions
            else {"success": False, "error_kind": "not_found"}
        )
    grouped: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in visible:
        grouped[row["entity_id"]].append(row)
    entities: list[dict[str, Any]] = []
    for identifier, mentions in grouped.items():
        entity_kind, label = parse_entity_id(identifier)
        if kind is not None and kind != entity_kind:
            continue
        entities.append(
            {
                "entity_id": identifier,
                "kind": entity_kind,
                "label": label,
                "mention_count": len(mentions),
                "hub_key": None,
            }
        )
    entities.sort(key=lambda item: (-item["mention_count"], item["entity_id"]))
    counts: dict[str, int] = defaultdict(int)
    for item in entities:
        counts[item["kind"]] += 1
    returned_entities = entities[:limit]
    hub_lookup_partial = False
    for item in returned_entities if scanned_rows == len(rows) else ():
        entity_kind, label = item["kind"], item["label"]
        page_key = f"entity-{entity_kind}-{label.replace('/', '-').replace('@', '-')}"
        if len(page_key) <= 60 and re.fullmatch(r"[a-z0-9-]+", page_key):
            hub_scopes = dict.fromkeys(
                (row["scope"], row["scope_id"]) for row in grouped[item["entity_id"]]
            )
        else:
            hub_scopes = {}
        for hub_scope, hub_scope_id in hub_scopes:
            if not (fast_policy and receipts_empty) and time.monotonic() >= deadline:
                hub_lookup_partial = True
                break
            if fast_policy and receipts_empty and hub_scope in source_cache:
                search_dirs, bindings, _, _ = source_cache[hub_scope]
                if not bindings and not any(
                    page_key in index_cache.get(directory / "wiki" / "index.md", {})
                    for directory in search_dirs
                ):
                    continue
            page = asyncio.run(
                service.read_exact_key(
                    page_key,
                    scope=hub_scope,
                    scope_id=(hub_scope_id or None) if hub_scope in {"session", "agent"} else None,
                    terminal_context=terminal_context,
                    record_access=False,
                    index_cache=index_cache,
                    source_cache=source_cache,
                )
            )
            if page is not None and (page.scope, page.scope_id or "") == (hub_scope, hub_scope_id):
                item["hub_key"] = page.key
                break
        if hub_lookup_partial:
            break
    result = {
        "success": True,
        "counts_by_kind": dict(sorted(counts.items())),
        "entities": returned_entities,
    }
    if scanned_rows < len(rows) or hub_lookup_partial:
        result.update(partial=True, scanned_rows=scanned_rows, total_rows=len(rows))
    return result
