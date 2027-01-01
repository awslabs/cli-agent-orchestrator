"""Bounded one-way import of Claude Code auto-memory Markdown files."""

from __future__ import annotations

import asyncio
import os
import re
import stat
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Optional

import frontmatter

from cli_agent_orchestrator.clients.database import MemoryMetadataModel
from cli_agent_orchestrator.models.memory import MemoryScope, MemoryType
from cli_agent_orchestrator.services.memory_archive.base import (
    ExportReport,
    ImportReport,
    MemoryArchiveBackend,
    MemoryImportConflict,
)
from cli_agent_orchestrator.services.memory_archive.okf import OkfArchiveBackend
from cli_agent_orchestrator.services.secret_gate import scan_for_secrets
from cli_agent_orchestrator.services.vault.binding import VaultBinding, resolve

if TYPE_CHECKING:
    from cli_agent_orchestrator.services.memory_service import MemoryService

MAX_FILES = 500
MAX_FILE_BYTES = 128 * 1024
SIMILARITY_THRESHOLD = 0.85
_ASCII = re.compile(r"[a-z0-9]+")
_SECTION = re.compile(r"^## \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\s*$", re.MULTILINE)
_TARGET_SCOPES = frozenset({"global", "project", "federated"})


@dataclass
class ClaudeImportReport(ImportReport):
    actions: dict[str, str] = field(default_factory=dict)
    warnings: dict[str, str] = field(default_factory=dict)
    parsed: int = 0
    duplicates: int = 0
    skipped_limit: int = 0


def _tokens(body: str) -> set[str]:
    # Words in any script. "\w" would cut Hindi, Tamil and Thai words at their
    # combining marks. U+FE00 to U+FE0F are marks too, but they follow emoji.
    return set(
        "".join(
            (
                c
                if c.isalnum()
                or (unicodedata.category(c) in ("Mn", "Mc") and not "\ufe00" <= c <= "\ufe0f")
                else " "
            )
            for c in body.lower()
        ).split()
    )


def _overlap(left: set[str], right: set[str]) -> bool:
    return bool(left and right) and len(left & right) / len(left | right) >= SIMILARITY_THRESHOLD


def _similar(left: set[str], right: set[str]) -> bool:
    # English letters and digits must match on their own too. Without a word in them,
    # a rule in Russian and its opposite, one word longer, would count as similar.
    return _overlap(left, right) and _overlap(
        set(_ASCII.findall(" ".join(left))), set(_ASCII.findall(" ".join(right)))
    )


def _latest_body(text: str) -> str:
    sections = list(_SECTION.finditer(text))
    body = text[sections[-1].end() :].strip() if sections else text
    if body.startswith("_Imported from Claude Code auto-memory (provider_import): "):
        body = body.split("\n\n", 1)[-1]
    if body.startswith("_Provider note: "):
        body = body.split("\n\n", 1)[-1]
    return body


class ClaudeCodeAutoMemoryBackend(MemoryArchiveBackend):
    format_name = "claude_code_auto_memory"

    def __init__(self, memory_service: MemoryService):
        self._svc = memory_service

    def export_bundle(
        self,
        scope: str,
        scope_id: Optional[str],
        dest: Path,
        include_history: bool,
        redact: bool,
        prune: bool = False,
    ) -> ExportReport:
        raise ValueError("claude_code_auto_memory is an import-only format")

    def _existing(self, scope: str, scope_id: Optional[str]) -> dict[str, set[str]]:
        with self._svc._get_db_session() as db:
            rows = (
                db.query(MemoryMetadataModel.key)
                .filter(
                    MemoryMetadataModel.scope == scope,
                    MemoryMetadataModel.source_kind == "native",
                    (
                        MemoryMetadataModel.scope_id == scope_id
                        if scope_id is not None
                        else MemoryMetadataModel.scope_id.is_(None)
                    ),
                )
                .all()
            )
        existing: dict[str, set[str]] = {}
        for (key,) in rows:
            path = self._svc.get_wiki_path(scope, scope_id, key)
            try:
                if path.is_file() and path.stat().st_size <= MAX_FILE_BYTES:
                    existing[key] = _tokens(_latest_body(path.read_text(encoding="utf-8")))
                else:
                    existing[key] = set()
            except (OSError, UnicodeError):
                existing[key] = set()
        return existing

    def import_bundle(
        self,
        src: Path,
        target_scope: str,
        conflict_policy: str,
        dry_run: bool,
        terminal_context: Optional[dict] = None,
    ) -> ClaudeImportReport:
        if target_scope not in _TARGET_SCOPES:
            raise ValueError("unsupported target scope for provider import")
        if conflict_policy != "skip":
            raise ValueError("provider import conflict policy must be skip")
        source = Path(src)
        try:
            root_fd = os.open(source, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as error:
            raise ValueError("import source must be a real directory") from error

        from cli_agent_orchestrator.services.memory_service import MemoryPartialWriteError

        try:
            scope_id = self._svc.resolve_scope_id(target_scope, terminal_context)
            if target_scope == MemoryScope.PROJECT.value and scope_id is None:
                raise ValueError("project import requires a resolvable project scope")
            if isinstance(resolve(target_scope, scope_id), VaultBinding):
                raise ValueError("vault-bound scopes cannot receive native provider imports")
            report = ClaudeImportReport(
                target_scope=target_scope, target_scope_id=scope_id, dry_run=dry_run
            )
            existing = self._existing(target_scope, scope_id)
            with os.scandir(root_fd) as directory:
                entries = sorted(entry.name for entry in directory if entry.name.endswith(".md"))
            filenames_by_key: dict[str, list[str]] = {}
            for name in entries:
                filename_key = name[:-3].lower().replace("_", "-").replace(" ", "-")
                try:
                    key = self._svc._sanitize_key(filename_key)
                except ValueError:
                    continue
                filenames_by_key.setdefault(key, []).append(name)

            def filename_order(name: str) -> tuple[str, bool, str]:
                filename_key = name[:-3].lower().replace("_", "-").replace(" ", "-")
                try:
                    key = self._svc._sanitize_key(filename_key)
                except ValueError:
                    return name, False, name
                return filenames_by_key[key][0], name[:-3] != key, name

            entries.sort(key=filename_order)
            report.skipped_limit = max(0, sum(name != "MEMORY.md" for name in entries) - MAX_FILES)
            planned: dict[str, str] = {}
            file_count = 0
            for name in entries:
                if name == "MEMORY.md":
                    report.actions[name] = "skip_index"
                    continue
                file_count += 1
                if file_count > MAX_FILES:
                    break
                try:
                    if any(
                        unicodedata.category(character).startswith("C")
                        or character in "\u2028\u2029"
                        for character in name
                    ):
                        raise ValueError("unsafe filename")
                    try:
                        descriptor = os.open(
                            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd
                        )
                        try:
                            info = os.fstat(descriptor)
                            if not stat.S_ISREG(info.st_mode):
                                raise ValueError("not a regular file")
                            if info.st_nlink > 1:
                                raise ValueError("multiply linked file")
                            if info.st_size > MAX_FILE_BYTES:
                                raise ValueError("file exceeds 128 KiB")
                            with os.fdopen(descriptor, "rb", closefd=False) as input_file:
                                raw = input_file.read(MAX_FILE_BYTES + 1)
                            if len(raw) > MAX_FILE_BYTES:
                                raise ValueError("file exceeds 128 KiB")
                        finally:
                            os.close(descriptor)
                    except OSError:
                        self._reject(report, name, "unreadable file")
                        continue
                    text = raw.decode("utf-8")
                    if "\x00" in text:
                        raise ValueError("NUL byte in file")
                    secret = scan_for_secrets(text)
                    if secret:
                        raise ValueError(f"matched credential pattern {secret}")
                    try:
                        post = frontmatter.loads(text)
                    except Exception as error:
                        raise ValueError("malformed frontmatter") from error
                    if not isinstance(post.metadata, dict):
                        raise ValueError("malformed frontmatter")
                    filename_key = name[:-3].lower().replace("_", "-").replace(" ", "-")
                    if not filename_key or filename_key in {".", ".."}:
                        raise ValueError("unsafe filename")
                    key = self._svc._sanitize_key(filename_key)
                    preferred = post.metadata.get("name")
                    if (
                        isinstance(preferred, str)
                        and len(preferred) <= 60
                        and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", preferred)
                    ):
                        key = preferred
                    metadata = post.metadata.get("metadata") or {}
                    if not isinstance(metadata, dict):
                        raise ValueError("malformed metadata.type")
                    raw_type = metadata.get("type", post.metadata.get("type", "reference"))
                    try:
                        memory_type = (
                            MemoryType(raw_type).value
                            if isinstance(raw_type, str) and len(raw_type) <= 32
                            else "reference"
                        )
                    except ValueError:
                        memory_type = "reference"
                    description = post.metadata.get("description", "")
                    if not isinstance(description, str):
                        raise ValueError("invalid description")
                    body = f"{description.strip()}\n\n{post.content.strip()}".strip()
                    body, _ = OkfArchiveBackend._escape_structural_markers(body)
                    token_set = _tokens(body)
                    title = post.metadata.get("name", key)
                    if not isinstance(title, str):
                        raise ValueError("invalid name")
                    title, _ = OkfArchiveBackend._escape_structural_markers(title.strip())
                    attribution, _ = OkfArchiveBackend._escape_structural_markers(
                        f"_Imported from Claude Code auto-memory (provider_import): {name}_"
                    )
                    body = f"{attribution}\n\n_Provider note: {title}_\n\n{body}"
                    if scan_for_secrets(body):
                        raise ValueError("imported content matched credential pattern")
                    report.parsed += 1
                    if key in planned:
                        report.skipped_conflict += 1
                        report.actions[name] = f"skip_key_collision: {key} (with {planned[key]})"
                        continue
                    if (
                        key in existing
                        or self._svc.get_wiki_path(target_scope, scope_id, key).exists()
                    ):
                        report.skipped_conflict += 1
                        report.duplicates += 1
                        report.actions[name] = "skip_same_key"
                        continue
                    match = next(
                        (
                            old_key
                            for old_key, old_tokens in existing.items()
                            if _similar(token_set, old_tokens)
                        ),
                        None,
                    )
                    if match:
                        report.skipped_conflict += 1
                        report.duplicates += 1
                        report.actions[name] = f"skip_similar: {match}"
                        continue
                    context = dict(terminal_context or {})
                    context.pop("terminal_id", None)
                    context["provider"] = "claude_code"
                    self._svc._validate_store_request(
                        body,
                        target_scope,
                        memory_type,
                        key,
                        "provider-import",
                        context,
                        _allow_provider_import=True,
                    )
                    self._svc._require_writable_key(key)
                    self._svc._assert_no_cross_tier_collision(
                        key, target_scope, scope_id, target_source_kind="native"
                    )
                    if not dry_run:
                        try:
                            asyncio.run(
                                self._svc.store(
                                    content=body,
                                    scope=target_scope,
                                    memory_type=memory_type,
                                    key=key,
                                    tags="provider-import",
                                    terminal_context=context,
                                    _allow_provider_import=True,
                                )
                            )
                        except MemoryImportConflict:
                            report.skipped_conflict += 1
                            report.duplicates += 1
                            report.actions[name] = "skip_same_key"
                            continue
                        except MemoryPartialWriteError as error:
                            # The note's text is saved, so it counts as imported.
                            report.warnings[name] = str(error)
                    existing[key] = token_set
                    planned[key] = name
                    report.imported += 1
                    action = "would_import" if dry_run else "imported"
                    report.actions[name] = f"{action}: {key}" if key != name[:-3] else action
                except UnicodeError:
                    self._reject(report, name, "unreadable file")
                except OSError as error:
                    self._reject(report, name, f"store failed: {type(error).__name__}")
                except ValueError as error:
                    self._reject(report, name, str(error))
            return report
        finally:
            os.close(root_fd)

    @staticmethod
    def _reject(report: ClaudeImportReport, name: str, reason: str) -> None:
        report.rejected += 1
        report.errors[name] = reason
        report.actions[name] = "rejected"
