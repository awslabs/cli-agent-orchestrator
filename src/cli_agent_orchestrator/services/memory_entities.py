"""Rebuildable entity mentions derived from native memory topics."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from typing import Any, Optional

from sqlalchemy import text

KINDS = frozenset({"host", "repo", "tool", "pr", "issue", "person", "role", "episode"})
_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}(?:/[a-z0-9][a-z0-9._-]{0,63})?")
_QUALIFIER = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_REFERENCE = re.compile(r"\b(PR|issue)\s+#([0-9]{1,18})\b", re.IGNORECASE)
_HEADER_TAGS = re.compile(r"^<!-- id: .*? \| tags: (.*?) -->$", re.MULTILINE)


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
    return kind, name


def configuration() -> tuple[bool, dict[str, str]]:
    from cli_agent_orchestrator.services.settings_service import get_memory_settings

    settings = get_memory_settings()
    if settings.get("enabled") is False:
        return False, {}
    config = settings.get("entities", {})
    if not isinstance(config, dict):
        return False, {}
    enabled = config.get("enabled") is True
    if not enabled:
        return False, {}
    aliases = config.get("aliases", {})
    if not isinstance(aliases, dict):
        raise ValueError("invalid entity aliases")
    for alias, canonical in aliases.items():
        if parse_entity_id(alias)[0] != parse_entity_id(canonical)[0] or alias == canonical:
            raise ValueError("invalid entity alias")
    for alias in aliases:
        visited = {alias}
        target = aliases[alias]
        while target in aliases:
            if target in visited:
                raise ValueError("entity alias cycle")
            visited.add(target)
            target = aliases[target]
    return True, aliases


def _canonical(entity_id: str, aliases: dict[str, str]) -> str:
    while entity_id in aliases:
        entity_id = aliases[entity_id]
    return entity_id


def extract_mentions(topic: str, aliases: dict[str, str]) -> dict[str, str]:
    header = _HEADER_TAGS.search(topic)
    tags = header.group(1).split(",") if header else []
    mentions: dict[str, str] = {}
    for tag in tags:
        value = tag.strip().lower()
        try:
            parse_entity_id(value)
        except ValueError:
            continue
        mentions[_canonical(value, aliases)] = "tag"
    authored_text = topic.split("\n## See Also\n", 1)[0]
    for match in _REFERENCE.finditer(authored_text):
        kind = "pr" if match.group(1).lower() == "pr" else "issue"
        entity_id = f"{kind}:{int(match.group(2))}"
        mentions.setdefault(_canonical(entity_id, aliases), "content")
    for alias in sorted(aliases):
        alias_kind, alias_name = parse_entity_id(alias)
        if alias_kind != "host":
            continue
        pattern = rf"(?<![a-z0-9._-]){re.escape(alias_name)}(?![a-z0-9._-])"
        if re.search(pattern, authored_text, flags=re.IGNORECASE):
            mentions.setdefault(_canonical(alias, aliases), "content")
    return mentions


def ensure_tables(connection: Any) -> None:
    connection.execute(
        text(
            "CREATE TABLE IF NOT EXISTS memory_mentions ("
            "scope TEXT NOT NULL, scope_id TEXT NOT NULL, key TEXT NOT NULL, "
            "entity_id TEXT NOT NULL, origin TEXT NOT NULL, status TEXT NOT NULL, "
            "PRIMARY KEY (scope, scope_id, key, entity_id))"
        )
    )
    connection.execute(
        text("CREATE INDEX IF NOT EXISTS ix_memory_mentions_entity ON memory_mentions(entity_id)")
    )
    connection.execute(
        text(
            "CREATE TABLE IF NOT EXISTS memory_entities ("
            "entity_id TEXT PRIMARY KEY, kind TEXT NOT NULL, label TEXT NOT NULL, "
            "aliases_json TEXT NOT NULL)"
        )
    )


def _replace_entities(connection: Any, aliases: dict[str, str]) -> None:
    connection.execute(text("DELETE FROM memory_entities"))
    identifiers = connection.execute(
        text("SELECT DISTINCT entity_id FROM memory_mentions ORDER BY entity_id")
    ).scalars()
    for entity_id in identifiers:
        kind, name = parse_entity_id(entity_id)
        matching = sorted(alias for alias in aliases if _canonical(alias, aliases) == entity_id)
        connection.execute(
            text(
                "INSERT INTO memory_entities (entity_id, kind, label, aliases_json) "
                "VALUES (:entity_id, :kind, :label, :aliases_json)"
            ),
            {
                "entity_id": entity_id,
                "kind": kind,
                "label": name,
                "aliases_json": json.dumps(matching),
            },
        )


def sync_topic(engine: Any, scope: str, scope_id: Optional[str], key: str, topic: str) -> None:
    enabled, aliases = configuration()
    if not enabled:
        return
    mentions = extract_mentions(topic, aliases)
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
        _replace_entities(connection, aliases)


def forget_topic(engine: Any, scope: str, scope_id: Optional[str], key: str) -> None:
    enabled, aliases = configuration()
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
        _replace_entities(connection, aliases)


def rebuild(engine: Any, topics: list[tuple[str, Optional[str], str, str]]) -> None:
    enabled, aliases = configuration()
    if not enabled:
        return
    extracted = [
        (scope, scope_id, key, extract_mentions(body, aliases))
        for scope, scope_id, key, body in topics
    ]
    with engine.begin() as connection:
        ensure_tables(connection)
        connection.execute(text("DELETE FROM memory_mentions"))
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
        _replace_entities(connection, aliases)


async def map_entities(
    service: Any,
    *,
    scope: Optional[str] = None,
    entity_id: Optional[str] = None,
    kind: Optional[str] = None,
    limit: int = 20,
    terminal_context: Optional[dict[str, Any]] = None,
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
        entity_id = _canonical(entity_id, aliases)
    with service._get_db_session() as db:
        ensure_tables(db)
        rows = (
            db.execute(
                text(
                    "SELECT scope, scope_id, key, entity_id, origin, status FROM memory_mentions ORDER BY scope, scope_id, key, entity_id"
                )
            )
            .mappings()
            .all()
        )
    identities: dict[tuple[str, str, str], Any] = {}
    visible: list[dict[str, str]] = []
    for row in rows:
        if scope is not None and row["scope"] != scope:
            continue
        identity = (row["scope"], row["scope_id"], row["key"])
        if identity not in identities:
            candidate = await service.read_exact_key(
                row["key"],
                scope=row["scope"],
                terminal_context=terminal_context,
                record_access=False,
            )
            identities[identity] = (
                candidate
                if candidate is not None
                and (candidate.scope, candidate.scope_id or "", candidate.key) == identity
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
        return (
            {"success": True, "entity_id": entity_id, "mentions": detail_mentions[:limit]}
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
        page_key = f"entity-{entity_kind}-{label.replace('/', '-').replace('@', '-')}"
        hub_key = None
        for row in mentions:
            page = await service.read_exact_key(
                page_key,
                scope=row["scope"],
                terminal_context=terminal_context,
                record_access=False,
            )
            if page is not None and (page.scope_id or "") == row["scope_id"]:
                hub_key = page.key
                break
        entities.append(
            {
                "entity_id": identifier,
                "kind": entity_kind,
                "label": label,
                "mention_count": len(mentions),
                "hub_key": hub_key,
            }
        )
    entities.sort(key=lambda item: (-item["mention_count"], item["entity_id"]))
    counts: dict[str, int] = defaultdict(int)
    for item in entities:
        counts[item["kind"]] += 1
    return {
        "success": True,
        "counts_by_kind": dict(sorted(counts.items())),
        "entities": entities[:limit],
    }
