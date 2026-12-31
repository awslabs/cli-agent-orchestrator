"""Memory commands for CLI Agent Orchestrator CLI."""

import asyncio
import dataclasses
import json
import logging
import os
import re
import shutil
import unicodedata
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import click

from cli_agent_orchestrator.constants import (
    DATABASE_FILE,
    MEMORY_ARCHIVE_DEFAULT_FORMAT,
    MEMORY_BASE_DIR,
)
from cli_agent_orchestrator.models.memory import MemoryScope, MemoryType
from cli_agent_orchestrator.services import memory_doctor
from cli_agent_orchestrator.services.memory_service import (
    MemoryDisabledError,
    MemoryPartialWriteError,
    MemoryService,
)
from cli_agent_orchestrator.services.settings_service import is_non_accessing_inspection_enabled

logger = logging.getLogger(__name__)


def _get_memory_service() -> MemoryService:
    return MemoryService()


def _cwd_context() -> dict:
    """Build terminal context from current working directory for scope resolution."""
    return {"cwd": os.path.realpath(os.getcwd())}


def _run_async(coro):
    """Run an async coroutine synchronously."""
    return asyncio.run(coro)


def _safe_report_name(name: str) -> str:
    if any(
        unicodedata.category(character).startswith("C") or character in "\u2028\u2029"
        for character in name
    ):
        return repr(name)
    return name


_VALID_KEY_RE = re.compile(r"^[a-z0-9\-]+$")
_MAX_KEY_LENGTH = 60  # mirrors MemoryService._sanitize_key


def _validate_key(key: str) -> str:
    """Validate memory key. Only [a-z0-9-] up to 60 chars (matches service)."""
    if not _VALID_KEY_RE.match(key):
        raise click.BadParameter(
            f"Invalid key '{key}'. Keys may only contain lowercase letters, digits, and hyphens.",
            param_hint="'KEY'",
        )
    if len(key) > _MAX_KEY_LENGTH:
        raise click.BadParameter(
            f"Key '{key}' exceeds {_MAX_KEY_LENGTH}-character limit.",
            param_hint="'KEY'",
        )
    return key


@click.group()
def memory():
    """Manage CAO memories."""


@memory.command(name="store")
@click.argument("content")
@click.option(
    "--scope",
    type=click.Choice(["global", "project", "federated"]),
    default="project",
)
@click.option(
    "--memory-type", type=click.Choice([kind.value for kind in MemoryType]), default="project"
)
@click.option("--key")
@click.option("--tags", default="")
@click.option("--kind", type=click.Choice(["fact", "ruling", "state"]))
@click.option(
    "--approved-rule", is_flag=True, help="Change a listed standing rule (operator only)."
)
def store_note(
    content: str,
    scope: str,
    memory_type: str,
    key: Optional[str],
    tags: str,
    kind: Optional[str],
    approved_rule: bool,
):
    """Store a local note."""
    try:
        memory = _run_async(
            _get_memory_service().store(
                content=content,
                scope=scope,
                memory_type=memory_type,
                key=key,
                tags=tags,
                kind=kind,
                terminal_context=_cwd_context(),
                _approved_rule=approved_rule,
                _background_compile=False,  # this loop ends with the save
            )
        )
    except MemoryPartialWriteError as error:
        raise click.ClickException(
            f"Memory was written to {error.file_path}, but metadata is incomplete. "
            f"Run `{error.repair_command}`."
        ) from error
    except (ValueError, MemoryDisabledError) as error:
        raise click.ClickException(str(error)) from error
    click.echo(f"Stored {memory.scope}/{memory.key}")
    if any(item.reason == "state_replace" for item in memory.superseded):
        click.echo("Replaced the previous text; it stays in the note's history.")
    if memory.not_replaced:
        click.echo(memory.not_replaced)


@memory.command(
    name="dream", short_help="Consolidate a memory snapshot without changing its source."
)
@click.option(
    "--scope", type=click.Choice(["global", "project"]), default="global", show_default=True
)
@click.option(
    "--dry-run", is_flag=True, required=True, help="Required; live application is not available."
)
@click.option("--staging-root", type=click.Path(path_type=Path), default=None)
def dream_cmd(scope: str, dry_run: bool, staging_root: Path | None) -> None:
    """Consolidate an isolated memory snapshot; never change the source store."""
    from cli_agent_orchestrator.constants import CAO_HOME_DIR, DATABASE_FILE
    from cli_agent_orchestrator.services import settings_service
    from cli_agent_orchestrator.services.memory_dream import run_dry_run

    if not settings_service.is_memory_enabled():
        raise click.ClickException("memory is disabled; cannot run dream dry run")
    service = _get_memory_service()
    context = _cwd_context()
    scope_id = service.resolve_scope_id(scope, context) if scope == "project" else None
    if scope == "project" and not scope_id:
        raise click.ClickException("cannot resolve project scope")
    settings = settings_service.get_memory_settings()
    dream_settings = settings.get("dream")
    days = dream_settings.get("retention_days", 7) if isinstance(dream_settings, dict) else 7
    try:
        days = settings_service.validate_dream_retention_days(days)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    ranking = settings.get("ranking")
    from cli_agent_orchestrator.services.memory_scoring import validate_default_sort

    sort_by = validate_default_sort(
        ranking.get("default_sort", "recency") if isinstance(ranking, dict) else "recency"
    )
    try:
        report = run_dry_run(
            service,
            scope,
            scope_id,
            staging_root or CAO_HOME_DIR / "memory-dream",
            DATABASE_FILE,
            context=context,
            sort_by=sort_by,
            retention_days=days,
        )
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(
        f"DRY-RUN scope={scope} approved={len(report.gate.approved)} blocked={len(report.gate.blocked)}"
    )
    click.echo(
        "counts=" + ", ".join(f"{kind}:{count}" for kind, count in sorted(report.counts.items()))
    )
    click.echo(
        "deferred_counts="
        + ", ".join(
            f"{kind}:{count}"
            for kind, count in sorted(Counter(item.kind for item in report.deferred).items())
        )
    )
    click.echo(
        f"ranking={sort_by} metrics_before={report.gate.before} metrics_after={report.gate.after}"
    )
    if report.gate.reason is not None:
        click.echo(f"gate_reason={report.gate.reason}")
    top = (report.gate.approved + report.gate.blocked)[:20]
    for change in top + tuple(change for change in report.gate.blocked if change not in top):
        state = "BLOCKED" if change in report.gate.blocked else "STAGED"
        click.echo(f"{state} {change.kind} {change.key}: {change.evidence}")
    for finding in report.deferred[:20]:
        click.echo(f"DEFERRED {finding.kind} {finding.key}: {finding.evidence}")


@dataclasses.dataclass(frozen=True)
class _FixtureFinding:
    path: Path
    shapes: tuple[str, ...]
    audit_events: int = 0
    audit_bytes: int = 0
    report_only: bool = False


_TOPIC_FIXTURE_KEYS = frozenset({"topic-x", "topic-y"})
_TOPIC_FIXTURE_LINES = frozenset({"alpha", "beta"})
_RETROSPECTOR_FIXTURE_KEY = "lesson"
_RETROSPECTOR_FIXTURE_TEXT = "Use X. Applies when: transforming Y."
_EDGE_FIXTURE_KEY_RE = re.compile(r"\b(?:source_key|target_key)=b-[0-9a-f]{8}\b")
_PROJECT_EDGE_RE = re.compile(r"\bscope_id=project(?:\s|$)")
_TRANSFORMER_PROMOTION_RE = re.compile(r"\bprofile=transformer(?:\s|$)")


def _fixture_audit_shape(line: str) -> str | None:
    if "[relationship_mutation]" in line and (
        _EDGE_FIXTURE_KEY_RE.search(line) or _PROJECT_EDGE_RE.search(line)
    ):
        return "fixture_relationship_audit"
    if "[instruction_promotion]" in line and _TRANSFORMER_PROMOTION_RE.search(line):
        return "transformer_promotion_audit"
    return None


def _scan_fixture_file(base_dir: Path, path: Path) -> _FixtureFinding | None:
    """Classify one regular Markdown file without following symlinks."""
    if path.is_symlink() or not path.is_file():
        return None
    try:
        path.resolve().relative_to(base_dir.resolve())
        relative = path.relative_to(base_dir)
    except (OSError, ValueError):
        return None
    if ".quarantine" in relative.parts:
        return None

    shapes: set[str] = set()
    audit_events = 0
    audit_bytes = 0
    if relative.parts[:2] == ("logs", "memory"):
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    shape = _fixture_audit_shape(line)
                    if shape is None:
                        continue
                    shapes.add(shape)
                    audit_events += 1
                    audit_bytes += len(line.encode("utf-8"))
        except OSError:
            return None
    else:
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        content_lines = {line.strip() for line in content.splitlines()}
        if path.stem in _TOPIC_FIXTURE_KEYS and _TOPIC_FIXTURE_LINES <= content_lines:
            shapes.add("fixture_topic_key")
        if path.stem == _RETROSPECTOR_FIXTURE_KEY and _RETROSPECTOR_FIXTURE_TEXT in content_lines:
            shapes.add("retrospector_fixture_text")

    if not shapes:
        return None
    return _FixtureFinding(
        path=path,
        shapes=tuple(sorted(shapes)),
        audit_events=audit_events,
        audit_bytes=audit_bytes,
        report_only=relative.parts[:2] == ("logs", "memory"),
    )


def _fixture_findings(base_dir: Path) -> list[_FixtureFinding]:
    if not base_dir.is_dir():
        return []
    return [
        finding
        for path in sorted(base_dir.rglob("*.md"))
        if (finding := _scan_fixture_file(base_dir, path)) is not None
    ]


def _fixture_memory_identity(base_dir: Path, path: Path) -> tuple[str, str | None, str] | None:
    """Return the native memory identity encoded by a canonical topic path."""
    try:
        relative = path.relative_to(base_dir)
    except ValueError:
        return None
    parts = relative.parts
    if len(parts) < 4 or parts[1] != "wiki":
        return None
    scope = parts[2]
    if scope not in {item.value for item in MemoryScope}:
        return None
    scope_id: Optional[str]
    if scope in {  # subset-ok: only session and agent paths include scope IDs
        MemoryScope.SESSION.value,
        MemoryScope.AGENT.value,
    }:
        if len(parts) != 5:
            return None
        scope_id, filename = parts[3], parts[4]
    else:
        if len(parts) != 4:
            return None
        scope_id = parts[0] if scope == MemoryScope.PROJECT.value else None
        filename = parts[3]
    key = Path(filename).stem
    service = MemoryService(base_dir=base_dir)
    if service.get_wiki_path(scope, scope_id, key).resolve() != path.resolve():
        return None
    return scope, scope_id, key


def _prepare_fixture_backup(base_dir: Path, backup: Path, findings: list[_FixtureFinding]) -> None:
    try:
        backup.resolve().relative_to(base_dir.resolve())
    except ValueError:
        pass
    else:
        raise click.ClickException("--backup must be outside the memory directory")
    if backup.exists() and (not backup.is_dir() or any(backup.iterdir())):
        raise click.ClickException("--backup must name a new or empty directory")

    # Finish every copy before moving the first source. A backup failure leaves
    # the memory home unchanged.
    for finding in findings:
        relative = finding.path.relative_to(base_dir)
        destination = backup / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(finding.path, destination, follow_symlinks=False)


_DOCTOR_CHECK_CHOICES = (*memory_doctor.CHECK_NAMES, "all")


def _split_words(value: str) -> tuple[str, ...]:
    words = tuple(dict.fromkeys(w.strip().lower() for w in value.split(",") if w.strip()))
    if not words:
        raise click.BadParameter("give at least one word", param_hint="'--state-words'")
    return words


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


@memory.command(name="doctor")
@click.option(
    "--fixtures",
    is_flag=True,
    help="Find known synthetic memory-test residue.",
)
@click.option(
    "--apply",
    "do_apply",
    is_flag=True,
    help="Back up and move matching topic files into memory/.quarantine/ (--fixtures only).",
)
@click.option(
    "--backup",
    type=click.Path(path_type=Path),
    default=None,
    help="Required backup directory for --apply.",
)
@click.option(
    "--check",
    "checks",
    multiple=True,
    type=click.Choice(_DOCTOR_CHECK_CHOICES),
    help=(
        "Run a read-only check; repeat it for several, or use 'all'. state: notes that look "
        "like working state (dry run). families: pairs of notes about the same thing. "
        "expiry: notes the expiry sweep never reaches or has not reached. recall: recall "
        "cost and repeats from the audit log, save counts from files and the DB. usage: "
        "handed out vs returned vs opened. These checks never write to the memory home, "
        "the database, the audit log or an index."
    ),
)
@click.option("--json", "as_json", is_flag=True, help="Print the --check report as JSON.")
@click.option(
    "--state-words",
    default=",".join(memory_doctor.DEFAULT_STATE_WORDS),
    show_default=True,
    help=(
        "Comma-separated words; a note without a state tag is a state candidate when one "
        "is a whole word of its key or title. The default lists words that name a task's "
        "progress rather than a lasting fact. A note tagged state or kind=state is a candidate."
    ),
)
@click.option(
    "--family-threshold",
    type=click.FloatRange(0.0, 1.0, min_open=True),
    default=memory_doctor.DEFAULT_FAMILY_THRESHOLD,
    show_default=True,
    help=(
        "Word-overlap (Jaccard) score on the title and first body lines at or above which "
        "two notes in one scope are a family pair. Below about 0.4, short notes that only "
        "share a topic start to pair; above it, rewordings of one note are missed."
    ),
)
@click.option(
    "--family-lines",
    type=click.IntRange(min=1),
    default=memory_doctor.DEFAULT_FAMILY_LINES,
    show_default=True,
    help="Body lines, after the title, compared for families. A note's gist is near the top.",
)
@click.option(
    "--key-prefix-tokens",
    type=click.IntRange(min=1),
    default=memory_doctor.DEFAULT_KEY_PREFIX_TOKENS,
    show_default=True,
    help=(
        "Shared leading key tokens (split on '-') that make a separate key-prefix signal. "
        "Fewer than 3 pairs most keys that only share a product or project name."
    ),
)
@click.option(
    "--sample",
    "sample_size",
    type=click.IntRange(min=0),
    default=memory_doctor.DEFAULT_SAMPLE_SIZE,
    show_default=True,
    help="Family pairs in the labelling sample; enough to see a false-match rate near 1 in 6.",
)
@click.option(
    "--seed",
    "sample_seed",
    type=int,
    default=memory_doctor.DEFAULT_SAMPLE_SEED,
    show_default=True,
    help="Random seed for the labelling sample, so a rerun picks the same pairs.",
)
@click.option(
    "--sample-out",
    type=click.Path(path_type=Path, dir_okay=False),
    default=None,
    help="Write the family labelling sample (CSV, label column empty) to this new file.",
)
@click.option(
    "--labels",
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
    default=None,
    help="A labelled sample (label = same or different) to compute the false-match rate.",
)
def doctor_cmd(
    fixtures: bool,
    do_apply: bool,
    backup: Path | None,
    checks: tuple[str, ...],
    as_json: bool,
    state_words: str,
    family_threshold: float,
    family_lines: int,
    key_prefix_tokens: int,
    sample_size: int,
    sample_seed: int,
    sample_out: Path | None,
    labels: Path | None,
) -> None:
    """Inspect memory hygiene. Fixture cleanup is a dry-run by default; --check only reads."""
    if fixtures and checks:
        raise click.UsageError("Run --fixtures and --check separately.")
    if checks:
        if do_apply or backup is not None:
            raise click.UsageError("--apply and --backup work with --fixtures only.")
        _doctor_checks(
            checks,
            as_json=as_json,
            options=memory_doctor.Options(
                state_words=_split_words(state_words),
                family_threshold=family_threshold,
                family_lines=family_lines,
                key_prefix_tokens=key_prefix_tokens,
                sample_size=sample_size,
                sample_seed=sample_seed,
                labels=labels,
            ),
            sample_out=sample_out,
        )
        return
    if not fixtures:
        raise click.UsageError(
            "Select a doctor check: --fixtures, or --check "
            f"{{{','.join(_DOCTOR_CHECK_CHOICES)}}}."
        )
    if do_apply and backup is None:
        raise click.UsageError("--apply requires --backup PATH.")
    if backup is not None and not do_apply:
        raise click.UsageError("--backup requires --apply.")

    base_dir = Path(MEMORY_BASE_DIR)
    findings = _fixture_findings(base_dir)
    audit_events = sum(finding.audit_events for finding in findings)
    audit_bytes = sum(finding.audit_bytes for finding in findings)
    mode = "APPLY" if do_apply else "DRY-RUN"
    click.echo(
        f"{mode} fixture_files={len(findings)} "
        f"audit_events={audit_events} audit_bytes={audit_bytes}"
    )
    for finding in findings:
        disposition = "report-only" if finding.report_only else "quarantine"
        click.echo(
            f"{disposition} {','.join(finding.shapes)} "
            f"{finding.path.relative_to(base_dir).as_posix()}"
        )
    if not do_apply or not findings:
        return

    movable_findings = [finding for finding in findings if not finding.report_only]
    if not movable_findings:
        click.echo("moved=0")
        return

    assert backup is not None
    _prepare_fixture_backup(base_dir, backup, movable_findings)
    service = MemoryService(base_dir=base_dir)
    quarantine = (
        base_dir
        / ".quarantine"
        / f"fixtures-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}"
    )
    moved = 0
    for finding in movable_findings:
        relative = finding.path.relative_to(base_dir)
        identity = _fixture_memory_identity(base_dir, finding.path)
        destination = quarantine / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(finding.path), str(destination))
        if identity is not None:
            scope, scope_id, key = identity
            # First, so a failure below can't leave the name in the usage receipts.
            service._blank_usage_receipts((key, scope, scope_id, "native"))
            index_path = service.get_index_path(scope, scope_id)
            if index_path.exists():
                timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                service._update_index(scope, scope_id, key, "", "", "", timestamp, "remove")
            service._delete_metadata(key, scope, scope_id)
        moved += 1
        click.echo(f"moved {relative.as_posix()} -> {destination.relative_to(base_dir).as_posix()}")
    click.echo(f"moved={moved} backup={backup}")


def _doctor_checks(
    checks: tuple[str, ...],
    *,
    as_json: bool,
    options: memory_doctor.Options,
    sample_out: Path | None,
) -> None:
    """Run the read-only checks. The only write is the sample, outside the store."""
    base_dir = Path(MEMORY_BASE_DIR)
    db_path = Path(DATABASE_FILE)
    selected = memory_doctor.CHECK_NAMES if "all" in checks else checks
    if sample_out is not None:
        if "families" not in selected:
            raise click.UsageError("--sample-out needs --check families (or all).")
        if _inside(sample_out, base_dir) or _inside(sample_out, db_path.parent):
            raise click.UsageError(
                "--sample-out must be outside the memory home and the database folder."
            )
        if sample_out.exists():
            raise click.UsageError("--sample-out must name a new file.")
    try:
        report, sample = memory_doctor.run_checks(base_dir, db_path, selected, options)
    except memory_doctor.DoctorInputError as exc:
        raise click.ClickException(str(exc)) from exc
    if sample_out is not None:
        try:
            memory_doctor.write_sample(sample_out, sample)
        except OSError as exc:
            raise click.ClickException(f"cannot write the sample: {exc}") from exc
        report["checks"]["families"]["sample"] = {
            "path": str(sample_out),
            "size": len(sample),
            "seed": options.sample_seed,
        }
    if as_json:
        click.echo(json.dumps(report, indent=2, sort_keys=True))
        return
    for line in memory_doctor.render_text(report):
        click.echo(line)


@memory.command(name="repair")
@click.option(
    "--apply",
    "do_apply",
    is_flag=True,
    default=False,
    help="Apply metadata and index repairs. The default is a pure-read dry-run.",
)
@click.option(
    "--receipt",
    "receipt_id",
    default=None,
    help="Plan or apply rollback for exactly one migration receipt.",
)
@click.option(
    "--add-headings",
    is_flag=True,
    default=False,
    help="With --apply, back up and add canonical headings to fallback-dated topics.",
)
def repair_cmd(do_apply, receipt_id, add_headings):
    """Reconcile topics into SQLite and index.md.

    Reconciles the surviving canonical topics. Dry-run unless --apply.
    """
    from cli_agent_orchestrator.services.memory_reconciliation import (
        MemoryReconciliationError,
        MemoryReconciliationService,
        MigrationReceiptNotFoundError,
        format_repair_error,
    )

    service = MemoryReconciliationService()

    def render_report(report):
        click.echo(report.summary_text())
        for record in report.records:
            identity = record.identity
            label = (
                f"{identity.scope}:{identity.scope_id or '-'}:{identity.key}"
                if identity is not None
                else record.file_path
            )
            actions = ",".join(action.value for action in record.actions)
            detail = f": {record.finding.message}" if record.finding is not None else ""
            click.echo(f"{record.status} {label} [{actions}]{detail}")

    try:
        if add_headings:
            report = service.reconcile(
                apply=do_apply,
                receipt_id=receipt_id,
                add_headings=True,
            )
        else:
            report = service.reconcile(apply=do_apply, receipt_id=receipt_id)
    except MemoryReconciliationError as exc:
        report = exc.report
        render_report(report)
        raise click.ClickException(str(exc))
    except MigrationReceiptNotFoundError as exc:
        raise click.ClickException(
            "migration receipt not found; run `cao memory vault status` "
            "and retry with a valid receipt id"
        ) from exc
    except Exception as exc:
        raise click.ClickException(
            f"memory repair failed: {format_repair_error(exc)}; run `cao memory repair --apply`"
        ) from exc

    render_report(report)
    if report.has_unresolved:
        raise click.exceptions.Exit(1)


def _vault_config():
    """Load the configured release-one vault or fail with a CLI-visible error."""
    from cli_agent_orchestrator.services.settings_service import get_vault_config

    try:
        config = get_vault_config()
    except Exception as exc:
        raise click.ClickException(f"vault configuration unavailable: {exc}") from exc
    if not config.enabled:
        raise click.ClickException("memory vault is disabled by configuration")
    if not config.vaults:
        raise click.ClickException("memory vault has no configured vault")
    return config


def _configured_vault():
    """Return the sole release-one vault after checking configuration."""
    config = _vault_config()
    return config, config.vaults[0]


def _vault_scope_binding(scope: str, scope_id: str | None):
    """Resolve a configured writable vault mapping for migration."""
    from cli_agent_orchestrator.services.vault.binding import VaultBinding, resolve

    config, vault = _configured_vault()
    binding = resolve(scope, scope_id, vault_config=config)
    if not isinstance(binding, VaultBinding):
        raise click.ClickException(
            f"scope '{scope}' is not mapped to a configured vault; migration requires a vault binding"
        )
    if binding.vault_id != vault.id:
        raise click.ClickException(f"scope '{scope}' resolved to an unexpected vault binding")
    if not binding.writable:
        raise click.ClickException(f"scope '{scope}' vault mapping is not writable")
    return vault, binding


def _render_vault_payload(value, out_format: str) -> None:
    """Render content-free vault operation results consistently."""
    payload = dataclasses.asdict(value)
    if out_format == "json":
        click.echo(json.dumps(payload, indent=2, default=str, sort_keys=True))
        return
    for key, item in payload.items():
        if isinstance(item, list):
            item = ", ".join(f"{name}={count}" for name, count in item) if item else "-"
        click.echo(f"{key}: {item}")


@memory.group(name="vault")
def vault():
    """Inspect and maintain the configured Obsidian vault."""


def _parse_vault_map(value: str, project_dir: Path) -> dict:
    """Parse one ``--map 'Folder:scope'`` value into a mapping dict.

    ``agent`` mappings carry their profile name as a third segment
    (``Folder:agent:<profile>``) because, unlike a project, there is no
    identity to derive it from. Project ``scope_id`` is derived with the
    same resolver recall uses, so the stored mapping matches the identity
    agents compute later.
    """
    folder = ""
    scope = ""
    scope_id: Optional[str] = None
    # Match the scope segment case-insensitively for every scope, the same
    # way the suffix check below does; the profile name keeps its case. A
    # regex on the original string, not an index into value.lower():
    # lowercasing can change length (e.g. 'İ'), which would shift the split.
    agent_match = re.fullmatch(r"(.*):agent:(.*)", value, re.IGNORECASE | re.DOTALL)
    if agent_match is not None:
        folder, scope_id = agent_match.group(1), agent_match.group(2)
        scope = "agent"
        if not scope_id:
            raise click.ClickException(
                f"invalid --map {value!r}: agent mappings need a profile, "
                "as in 'Agents/reviewer:agent:reviewer'"
            )
    else:
        for candidate in ("global", "project", "agent"):
            suffix = f":{candidate}"
            if value.lower().endswith(suffix):
                folder = value[: -len(suffix)]
                scope = candidate
                break
        if scope == "agent":
            raise click.ClickException(
                f"invalid --map {value!r}: agent mappings need a profile, "
                "as in 'Agents/reviewer:agent:reviewer'"
            )
        if not scope:
            raise click.ClickException(
                f"invalid --map {value!r}: expected 'Folder:global', "
                "'Folder:project', or 'Folder:agent:<profile>'"
            )
    folder = folder.strip().strip("/")
    if not folder:
        raise click.ClickException(f"invalid --map {value!r}: folder must not be empty")
    mapping: dict = {"folder": folder, "scope": scope, "writable": False}
    if scope == "project":
        from cli_agent_orchestrator.services.memory_service import resolve_project_id

        try:
            mapping["scope_id"] = resolve_project_id(project_dir)
        except Exception as exc:
            raise click.ClickException(
                f"could not derive a project scope_id from {project_dir}: {exc}"
            ) from exc
    elif scope == "agent":
        mapping["scope_id"] = scope_id
    return mapping


@vault.command(name="init")
@click.argument("root", type=click.Path(path_type=Path))
@click.option(
    "--map",
    "maps",
    multiple=True,
    required=True,
    help=(
        "Folder-to-scope mapping, repeatable: 'Folder:global', "
        "'Folder:project', or 'Folder:agent:<profile>'. Folders are "
        "vault-relative."
    ),
)
@click.option(
    "--managed",
    required=True,
    help="Vault-relative folder CAO may write managed notes into.",
)
@click.option(
    "--id",
    "vault_id",
    default="knowledge-vault",
    show_default=True,
    help="Identifier for the configured vault.",
)
@click.option(
    "--project-dir",
    # exists=True: a mistyped path would otherwise fall back to a hash
    # identity in resolve_project_id and silently bind the mapping to a
    # scope_id no agent ever computes.
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=None,
    help=(
        "Directory whose project identity a 'project' mapping binds to. "
        "Defaults to the current directory."
    ),
)
@click.option(
    "--force",
    is_flag=True,
    help="Replace an already-configured vault instead of refusing.",
)
def vault_init(root, maps, managed, vault_id, project_dir, force):
    """Configure a vault without hand-writing the memory.vault object.

    ROOT is the existing vault directory. The managed folder is created if
    needed and must lie inside one of the --map folders; that mapping
    becomes the single writable one. The built object is written through
    the whole-object memory.vault setter, so validation and the safe
    settings rewrite are the same as `cao config set memory.vault`.
    """
    from cli_agent_orchestrator.services import settings_service
    from cli_agent_orchestrator.services.vault.config import VaultConfig

    root = root.expanduser()
    if not root.is_dir():
        raise click.ClickException(
            f"vault root {root} does not exist or is not a directory; "
            "create the vault folder first, then re-run init"
        )
    root = root.resolve()

    # get_vault_config reads leniently (unreadable settings.json looks like
    # no config), so check readability explicitly: refuse early, before
    # creating anything, instead of failing in the settings rewrite after
    # the managed folder exists. --force cannot replace an unreadable file
    # either; the locked rewrite is fail-closed.
    if not settings_service.settings_readable():
        raise click.ClickException(
            "existing settings.json is unreadable; fix or remove it, then re-run init"
        )

    try:
        existing = settings_service.get_vault_config(canonicalize=False)
    except Exception as exc:
        if not force:
            raise click.ClickException(
                f"existing vault configuration is unreadable: {exc}; "
                "fix it, or pass --force to replace it"
            ) from exc
    else:
        if existing.vaults and not force:
            raise click.ClickException("a vault is already configured; pass --force to replace it")

    project_dir = (project_dir or Path.cwd()).expanduser().resolve()
    mappings = [_parse_vault_map(value, project_dir) for value in maps]

    managed = managed.strip().strip("/")
    containing = [
        mapping
        for mapping in mappings
        if managed == mapping["folder"] or managed.startswith(mapping["folder"] + "/")
    ]
    if len(containing) != 1:
        raise click.ClickException(
            f"--managed {managed!r} must lie inside exactly one --map folder"
        )
    containing[0]["writable"] = True

    vault_object = {
        "enabled": True,
        "vaults": [
            {
                "id": vault_id,
                "root": str(root),
                "managed_folder": managed,
                "mappings": mappings,
            }
        ],
    }
    # Validate before creating anything, so a rejected init leaves the
    # vault and settings.json exactly as they were. The setter validates
    # again on write; this pass only orders the side effects.
    try:
        VaultConfig.model_validate(vault_object)
    except Exception as exc:
        raise click.ClickException(f"invalid vault configuration: {exc}") from exc

    # Mapping folders must already exist, like the root: creating a
    # mistyped one would silently map an empty folder. Only the managed
    # folder (and any missing parents inside its mapping) is created.
    for mapping in mappings:
        mapping_path = root / mapping["folder"]
        if not mapping_path.is_dir():
            raise click.ClickException(
                f"--map folder {mapping['folder']!r} does not exist in the vault; "
                "create it first, then re-run init"
            )

    managed_path = (root / managed).resolve()
    if not managed_path.is_relative_to(root):
        raise click.ClickException(f"--managed {managed!r} resolves outside the vault root")
    if managed_path.exists() and not managed_path.is_dir():
        raise click.ClickException(f"managed folder {managed_path} exists and is not a directory")
    try:
        managed_path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise click.ClickException(
            f"could not create managed folder {managed_path}: {exc}"
        ) from exc

    try:
        settings_service.set_memory_setting("vault", vault_object)
    except Exception as exc:
        raise click.ClickException(f"could not save vault configuration: {exc}") from exc

    # Reload through the read path as the finishing check, the same
    # validation `cao memory vault status` starts from, without needing
    # the derived-state database a fresh install may not have yet.
    try:
        saved = settings_service.get_vault_config(canonicalize=False)
    except Exception as exc:
        raise click.ClickException(f"vault configuration saved but does not reload: {exc}") from exc
    if not saved.vaults:
        raise click.ClickException("vault configuration saved but no vault reloads")

    click.echo(f"Initialized vault {vault_id!r} at {root}")
    for mapping in mappings:
        label = mapping["scope"]
        if mapping.get("scope_id"):
            label = f"{label}:{mapping['scope_id']}"
        writable = ", writable" if mapping["writable"] else ""
        click.echo(f"mapping: {mapping['folder']} ({label}{writable})")
    click.echo(f"managed_folder: {managed}")
    for mapping in mappings:
        if not mapping["writable"]:
            # A mapped-but-read-only scope refuses agent stores at runtime,
            # which reads as a bug if init stays silent about it. Naming it
            # here makes the one-writable-mapping rule an informed choice:
            # leave the scope unmapped and its stores use native memory.
            click.echo(
                f"warning: mapping {mapping['folder']!r} ({mapping['scope']}) is "
                "read-only; agent stores for this scope will be refused. "
                "Leave it unmapped to use native memory instead."
            )
    if not saved.enabled:
        click.echo("warning: CAO_MEMORY_VAULT_ENABLED disables the vault for this process")
    click.echo("Next: cao memory vault reconcile --apply")


@vault.command(name="status")
@click.option(
    "--format",
    "out_format",
    type=click.Choice(["table", "json"], case_sensitive=False),
    default="table",
    show_default=True,
)
def vault_status(out_format):
    """Show durable vault projection status and configuration warnings."""
    from cli_agent_orchestrator.services.vault.status import get_vault_status

    config = _vault_config()
    for item in get_vault_status(config):
        payload = dataclasses.asdict(item)
        # A CLI invocation is a fresh process. Do not present this observation
        # as durable status retained from earlier processes.
        payload["process_local_unmapped_project_writes"] = (
            "process-local; unavailable in a fresh CLI process"
        )
        payload["process_local_unmapped_project_identities"] = (
            "process-local; unavailable in a fresh CLI process"
        )
        payload["process_local_non_writable_write_refusals"] = (
            "process-local; unavailable in a fresh CLI process"
        )
        payload["process_local_secret_gate_write_refusals"] = (
            "process-local; unavailable in a fresh CLI process"
        )
        payload["process_local_boundary_write_refusals"] = (
            "process-local; unavailable in a fresh CLI process"
        )
        if out_format == "json":
            click.echo(json.dumps(payload, indent=2, sort_keys=True))
            continue
        click.echo(f"vault_id: {payload['vault_id']}")
        for name in (
            "status_counts",
            "finding_counts",
            "recall_counters",
            "migration_receipts",
            "secret_acceptances",
        ):
            counts = payload[name]
            click.echo(f"{name}: " + (", ".join(f"{key}={value}" for key, value in counts) or "-"))
        for label, residual_rows in payload["inert_mappings"]:
            click.echo(f"mapping: {label}; residual_rows={residual_rows}")
        for warning in payload["warnings"]:
            click.echo(f"warning: {warning}")
        click.echo(
            "process_local_unmapped_project_writes: "
            "unavailable in a fresh CLI process (not durable status)"
        )
        click.echo(
            "process_local_unmapped_project_identities: "
            "unavailable in a fresh CLI process (not durable status)"
        )
        click.echo(
            "process_local_non_writable_write_refusals: "
            "unavailable in a fresh CLI process (not durable status)"
        )
        click.echo(
            "process_local_secret_gate_write_refusals: "
            "unavailable in a fresh CLI process (not durable status)"
        )
        click.echo(
            "process_local_boundary_write_refusals: "
            "unavailable in a fresh CLI process (not durable status)"
        )


@vault.command(name="scan")
@click.option(
    "--fingerprints",
    is_flag=True,
    default=False,
    help=(
        "Print pattern name and SHA-256 of every credential-shaped span in each "
        "scanned note, the values a cao.secret_ok acceptance needs. Terminal only; "
        "nothing is persisted."
    ),
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Accepted for explicit review workflows; scan is always read-only.",
)
def vault_scan(fingerprints, dry_run):
    """Scan vault notes (read-only).

    Scans the configured vault notes without changing files or derived rows.
    With --fingerprints, each credential-shaped span is listed as its pattern
    name and SHA-256, the two values a per-finding cao.secret_ok acceptance in
    that note's frontmatter needs. A span marked inside=<pattern> sits within
    another match, as the value does in NAME_TOKEN=value; both fingerprints
    must be accepted for it to be served raw. Fingerprints are shown only here,
    never stored.
    """
    from cli_agent_orchestrator.services.secret_gate import redact_secrets_with_acceptances
    from cli_agent_orchestrator.services.vault.parser import secret_scan_text
    from cli_agent_orchestrator.services.vault.scan import scan_vault

    _config, configured_vault = _configured_vault()
    report = scan_vault(configured_vault)
    if fingerprints:
        for note in report.notes:
            if note.parsed is None:
                continue
            _text, matches = redact_secrets_with_acceptances(
                secret_scan_text(note.parsed.region), ()
            )
            for match in matches:
                # A span inside another match (the value inside NAME_TOKEN=value)
                # passes raw only when both fingerprints are accepted.
                inside = f" inside={match.enclosed_by}" if match.enclosed_by else ""
                click.echo(
                    f"fingerprint: {note.vault_relpath} pattern={match.pattern} "
                    f"sha256={match.sha256}{inside}"
                )
    click.echo(
        f"Scanned {len(report.notes)} note(s); {report.total_bytes_scanned} bytes "
        f"(limit {report.max_total_bytes})."
    )
    for note in report.notes:
        click.echo(f"{note.status}: {note.vault_relpath}")


@vault.command(name="reconcile")
@click.option(
    "--apply",
    "do_apply",
    is_flag=True,
    default=False,
    help="Apply the derived-state projection. The default is a dry-run.",
)
@click.option(
    "--format",
    "out_format",
    type=click.Choice(["table", "json"], case_sensitive=False),
    default="table",
    show_default=True,
)
def vault_reconcile(do_apply, out_format):
    """Reconcile scanned vault notes into derived state."""
    from cli_agent_orchestrator.services.vault.reconcile import reconcile

    _config, configured_vault = _configured_vault()
    _render_vault_payload(reconcile(configured_vault, apply=do_apply), out_format)


@vault.command(name="rebuild")
@click.option(
    "--apply",
    "do_apply",
    is_flag=True,
    default=False,
    help="Required: delete and re-derive vault state, resetting vault access counts.",
)
def vault_rebuild(do_apply):
    """Delete and re-derive vault state.

    Requires --apply; vault access counts reset by design.
    """
    from cli_agent_orchestrator.services.vault.reconcile import rebuild

    if not do_apply:
        raise click.ClickException(
            "--apply is required because vault rebuild deletes and re-derives derived state"
        )
    _config, configured_vault = _configured_vault()
    _render_vault_payload(rebuild(configured_vault), "table")


@vault.command(name="migrate")
@click.option(
    "--scope",
    type=click.Choice(["global", "project", "agent"], case_sensitive=False),
    required=True,
    help="Native memory scope to migrate.",
)
@click.option("--scope-id", default=None, help="Explicit scope identifier for project or agent.")
@click.option(
    "--apply",
    "do_apply",
    is_flag=True,
    default=False,
    help="Write managed notes. The default is a dry-run report.",
)
@click.option(
    "--delete-source",
    is_flag=True,
    default=False,
    help=(
        "Take each native source out of the store after a complete migration: its file gets a "
        "new name (<key>.md.moved-<time>) and is not destroyed. A note that would lose content "
        "is not moved. Requires both confirmation flags."
    ),
)
@click.option(
    "--confirm-delete-source",
    is_flag=True,
    default=False,
    help="Second confirmation required with --delete-source.",
)
def vault_migrate(scope, scope_id, do_apply, delete_source, confirm_delete_source):
    """Migrate native memories into the vault.

    Writes them into a managed vault folder. Dry-run unless --apply.
    """
    from cli_agent_orchestrator.services.vault.migrate import StateNoteMigrationError, migrate_scope

    if delete_source and not do_apply:
        raise click.ClickException("--delete-source requires --apply")
    if delete_source and not confirm_delete_source:
        raise click.ClickException("--delete-source requires --confirm-delete-source")

    service = _get_memory_service()
    if scope != MemoryScope.GLOBAL.value and scope_id is None:
        scope_id = service.resolve_scope_id(scope, _cwd_context())
        if scope_id is None:
            raise click.ClickException(f"could not resolve scope_id for scope '{scope}'")
    if scope == MemoryScope.GLOBAL.value and scope_id is not None:
        raise click.ClickException("--scope-id is not allowed with --scope global")

    configured_vault, binding = _vault_scope_binding(scope, scope_id)
    try:
        report = migrate_scope(
            service,
            configured_vault,
            binding,
            scope=scope,
            scope_id=scope_id,
            apply=do_apply,
            delete_source=delete_source,
            confirm_delete_source=confirm_delete_source,
        )
    except StateNoteMigrationError as error:
        raise click.ClickException(str(error)) from error
    _render_vault_payload(report, "table")
    if report.set_aside:
        click.echo(
            f"{len(report.set_aside)} original(s) set aside under the names above. CAO does not "
            "read them any more. Delete them yourself if you do not need them."
        )
    if (delete_source or not do_apply) and (report.source_kept or report.failed):
        result = (
            f"{len(report.source_kept)} note(s) under source_kept, {report.failed} under errors. "
            "The original of a note that is not moved stays."
        )
        if delete_source:
            raise click.ClickException(f"Not a complete move: {result}")
        click.echo(f"With --delete-source, this would not be a complete move: {result}")


@memory.command(name="list")
@click.option(
    "--scope",
    type=click.Choice([s.value for s in MemoryScope], case_sensitive=False),
    default=None,
    help="Filter by scope (global, project, session, agent, federated).",
)
@click.option(
    "--type",
    "memory_type",
    type=click.Choice([t.value for t in MemoryType], case_sensitive=False),
    default=None,
    help="Filter by memory type (user, feedback, project, reference).",
)
@click.option(
    "--all",
    "scan_all",
    is_flag=True,
    default=False,
    help="Show memories from all projects, not just the current working directory.",
)
@click.option("--query", default=None, help="Query for the --explain relevance diagnostic.")
@click.option(
    "--explain",
    is_flag=True,
    default=False,
    help="Compare default and relevance recall without recording access; requires --query.",
)
@click.option(
    "--limit",
    type=click.IntRange(1, 100),
    default=10,
    show_default=True,
    help="Top-result limit for --explain.",
)
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["table", "json"]),
    default="table",
    show_default=True,
    help="Output format for --explain.",
)
def list_memories(scope, memory_type, scan_all, query, explain, limit, output_format):
    """List stored memories.

    By default shows global memories and memories for the current working directory.
    Use --all to show memories across all projects.
    """
    if explain and (not query or not query.strip()):
        raise click.UsageError("--explain requires --query.")
    if query is not None and not explain:
        raise click.UsageError("--query requires --explain.")
    if not explain:
        context = click.get_current_context()
        for parameter, flag in (("limit", "--limit"), ("output_format", "--format")):
            if context.get_parameter_source(parameter) is click.core.ParameterSource.COMMANDLINE:
                raise click.UsageError(f"{flag} requires --explain.")
    if explain:
        from cli_agent_orchestrator.services.settings_service import is_memory_enabled

        if not is_memory_enabled():
            raise click.ClickException("Memory is disabled (memory.enabled=false).")
        try:
            diagnostic = _run_async(
                _get_memory_service().recall_explain(
                    query=query,
                    scope=scope,
                    memory_type=memory_type,
                    limit=limit,
                    terminal_context=_cwd_context(),
                    scan_all=scan_all,
                )
            )
        except Exception as e:
            logger.debug("Memory explain failed: %s", e, exc_info=True)
            debug = os.environ.get("CAO_LOG_LEVEL", "").strip().upper() == "DEBUG"
            if debug:
                click.echo(f"Explain detail ({type(e).__name__}): {e}", err=True)
            hint = "details above" if debug else "re-run with CAO_LOG_LEVEL=DEBUG for details"
            raise click.ClickException(f"Explain failed ({type(e).__name__}); {hint}") from e
        if diagnostic is None:
            raise click.ClickException("Explain is disabled (memory.explain_enabled=false).")
        if output_format == "json":
            click.echo(json.dumps(diagnostic))
        else:
            _print_explain_table(diagnostic)
        return

    svc = _get_memory_service()
    try:
        terminal_context = {"cwd": os.path.realpath(os.getcwd())}
        memories = _run_async(
            svc.recall(
                scope=scope,
                memory_type=memory_type,
                limit=100,
                terminal_context=terminal_context,
                scan_all=scan_all,
                record_access=not is_non_accessing_inspection_enabled(),
            )
        )
    except Exception as e:
        raise click.ClickException(str(e))

    if not memories:
        click.echo("No memories found.")
        return

    # Table header
    header = f"{'KEY':<30} {'SCOPE':<10} {'TYPE':<12} {'TAGS':<20} {'UPDATED'}"
    click.echo(header)
    click.echo("-" * len(header))

    for mem in memories:
        updated = mem.updated_at.strftime("%Y-%m-%d %H:%M")
        tags = mem.tags if mem.tags else ""
        marker = f"  [{mem.lifecycle_status}]" if mem.lifecycle_status is not None else ""
        click.echo(
            f"{mem.key:<30} {mem.scope:<10} {mem.memory_type:<12} {tags:<20} {updated}{marker}"
        )


def _print_explain_table(diagnostic: dict) -> None:
    """Render only the content-minimizing diagnostic fields."""
    click.echo(f"Query: {diagnostic['query']}")
    click.echo(
        f"Pool: {diagnostic['pool_size']}  Candidates/source: {diagnostic['candidate_limit']}"
    )
    header = f"{'KEY':<30} {'SCOPE':<10} {'SRC':<8} {'TIER':<10} {'LEX':>6} {'AGE×':>6} {'REL':>6} {'REL#':>5} {'DEF#':>5} {'REC':>5} {'SUP':>5} {'INJ':>9}"
    click.echo(header)
    click.echo("-" * len(header))
    for row in diagnostic["candidates"]:
        rel_rank = row["relevance_rank"] if row["relevance_rank"] is not None else "-"
        def_rank = row["recency_rank"] if row["recency_rank"] is not None else "-"
        click.echo(
            f"{row['key']:<30} {row['scope']:<10} {row['source_kind']:<8} {row['tier']:<10} "
            f"{row['lexical']:>6.4f} {row['recency_factor']:>6.4f} {row['relevance']:>6.4f} "
            f"{rel_rank!s:>5} {def_rank!s:>5} {str(row['recovered']):>5} {str(row['superseded']):>5} {row['injection']:>9}"
        )
    click.echo(
        f"Lexical degenerate: {str(bool(diagnostic.get('lexical_degenerate', False))).lower()}"
    )


@memory.command()
@click.argument("key")
@click.option(
    "--scope",
    type=click.Choice([s.value for s in MemoryScope], case_sensitive=False),
    default=None,
    help="Scope to search in. Searches all scopes if omitted.",
)
def show(key, scope):
    """Display full content of a memory."""
    _validate_key(key)
    svc = _get_memory_service()
    try:
        match = _run_async(
            svc.read_exact_key(
                key,
                scope=scope,
                terminal_context=_cwd_context(),
                scan_all=True,
                record_access=not is_non_accessing_inspection_enabled(),
            )
        )
    except Exception as e:
        raise click.ClickException(str(e))

    if not match:
        raise click.ClickException(f"Memory '{key}' not found.")

    click.echo(f"Key:     {match.key}")
    click.echo(f"Scope:   {match.scope}")
    click.echo(f"Type:    {match.memory_type}")
    if match.kind is not None:
        click.echo(f"Kind:    {match.kind}")
    click.echo(f"Tags:    {match.tags or '(none)'}")
    click.echo(f"Created: {match.created_at.strftime('%Y-%m-%d %H:%M:%S')}")
    click.echo(f"Updated: {match.updated_at.strftime('%Y-%m-%d %H:%M:%S')}")
    if match.lifecycle_status is not None:
        click.echo(f"Status:  {match.lifecycle_status}")
    click.echo(f"File:    {match.file_path}")
    click.echo()
    click.echo(match.content)


@memory.command()
@click.argument("key")
@click.option(
    "--scope",
    type=click.Choice([s.value for s in MemoryScope], case_sensitive=False),
    default="project",
    help="Scope of the memory to delete (default: project).",
)
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation prompt.")
def delete(key, scope, yes):
    """Delete a memory by key."""
    _validate_key(key)
    if not yes:
        click.confirm(f"Delete memory '{key}'?", abort=True)

    svc = _get_memory_service()
    try:
        deleted = _run_async(svc.forget(key=key, scope=scope, terminal_context=_cwd_context()))
    except Exception as e:
        raise click.ClickException(str(e))

    if deleted.action == "deleted":
        click.echo(f"Deleted memory '{key}' (scope: {scope}).")
    elif deleted.action == "deindexed":
        click.echo(f"De-indexed '{key}'; the file is retained in your vault at {deleted.path}.")
    elif deleted.action == "deleted_and_deindexed":
        click.echo(
            f"Deleted native memory '{key}' and de-indexed the retained vault file at {deleted.path}."
        )
    else:
        raise click.ClickException(f"Memory '{key}' not found in scope '{scope}'.")


@memory.command()
@click.option(
    "--scope",
    type=click.Choice([s.value for s in MemoryScope], case_sensitive=False),
    required=True,
    help="Scope to clear (required). One of: global, project, session, agent, federated.",
)
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation prompt.")
def clear(scope, yes):
    """Clear all memories for a given scope. Requires --scope."""
    if not yes:
        click.confirm(f"Clear all {scope}-scoped memories?", abort=True)

    svc = _get_memory_service()
    ctx = _cwd_context()
    try:
        memories = _run_async(svc.recall(scope=scope, limit=1000, terminal_context=ctx))
    except Exception as e:
        raise click.ClickException(str(e))

    if not memories:
        click.echo(f"No {scope}-scoped memories to clear.")
        return

    deleted_count = 0
    for mem in memories:
        try:
            # Pass scope_id from the recalled memory so session/agent
            # deletes target the nested on-disk path (the CLI cwd
            # context lacks session_name/agent_profile).
            result = _run_async(
                svc.forget(
                    key=mem.key,
                    scope=scope,
                    terminal_context=ctx,
                    scope_id=mem.scope_id,
                )
            )
            if result.action in {"deleted", "deindexed", "deleted_and_deindexed"}:
                deleted_count += 1
        except Exception:
            click.echo(f"Warning: Failed to delete '{mem.key}'.", err=True)

    click.echo(f"Cleared {deleted_count} {scope}-scoped memory(ies).")


@memory.command(name="lint")
@click.option(
    "--scope",
    type=click.Choice([s.value for s in MemoryScope], case_sensitive=False),
    default=None,
    help="Restrict lint to one scope (default: all four).",
)
@click.option(
    "--format",
    "out_format",
    type=click.Choice(["table", "json"], case_sensitive=False),
    default="table",
    show_default=True,
    help="Output format. JSON includes ISO-8601 detected_at per row.",
)
def lint_cmd(scope, out_format):
    """Run wiki lint detectors and print findings.

    \b
    Exit codes:
      0  no error-severity issues found
      1  one or more error-severity issues found
      2  CLI / project resolution failure (handled by Click)
    """
    import json as _json

    from cli_agent_orchestrator.services import settings_service
    from cli_agent_orchestrator.services.wiki_lint import (
        compute_exit_code,
        run_lint,
    )

    is_json = out_format.lower() == "json"
    if not settings_service.is_memory_lint_enabled():
        message = (
            "Memory lint is disabled by configuration "
            "(memory.lint_enabled=false or CAO_MEMORY_LINT_ENABLED=false)."
        )
        click.echo(message, err=is_json)
        if is_json:
            click.echo("[]")
        raise click.exceptions.Exit(0)

    svc = _get_memory_service()
    ctx = _cwd_context()
    try:
        # Resolve project_hash via the same chain `cao memory list` uses.
        project_hash = svc.resolve_scope_id("project", ctx) or "unknown"
    except Exception as e:
        raise click.ClickException(f"failed to resolve project identity: {e}")

    try:
        issues = _run_async(run_lint(project_hash, scope=scope))
    except Exception as e:
        raise click.ClickException(f"lint run failed: {e}")

    # Emit a top-line completion summary for visibility even when the result
    # list is empty. Routed to stderr under --format json so stdout stays a
    # clean, parseable JSON stream.
    completion = next(
        (
            i.description
            for i in issues
            if i.issue_type == "lint_error" and i.description.startswith("lint_run_completed:")
        ),
        "lint_run_completed: 0/5",
    )
    click.echo(completion, err=is_json)

    # The completion summary is echoed above; drop it from the rendered
    # payload/table and the exit-code computation so it isn't duplicated and
    # the "No lint issues found." branch can still fire on a clean run.
    issues = [
        i
        for i in issues
        if not (i.issue_type == "lint_error" and i.description.startswith("lint_run_completed:"))
    ]

    if is_json:
        payload = [
            {
                "issue_type": i.issue_type,
                "key": i.key,
                "related_key": i.related_key,
                "description": i.description,
                "severity": i.severity,
                "detected_at": i.detected_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            for i in issues
        ]
        click.echo(_json.dumps(payload, indent=2))
    else:
        if not issues:
            click.echo("No lint issues found.")
            raise click.exceptions.Exit(compute_exit_code(issues))
        header = f"{'SEVERITY':<8} {'TYPE':<18} {'KEY':<30} {'DETECTED':<22} DESCRIPTION"
        click.echo(header)
        click.echo("-" * len(header))
        for i in issues:
            ts = i.detected_at.strftime("%Y-%m-%d %H:%M:%SZ")
            click.echo(f"{i.severity:<8} {i.issue_type:<18} {i.key:<30} {ts:<22} {i.description}")

    raise click.exceptions.Exit(compute_exit_code(issues))


@memory.command(name="compact")
@click.option(
    "--scope",
    # As for heal, session/agent need a context that the cwd cannot provide.
    type=click.Choice(
        [MemoryScope.GLOBAL.value, MemoryScope.PROJECT.value, MemoryScope.FEDERATED.value],
        case_sensitive=False,
    ),
    default="global",
    show_default=True,
    help="Scope to compact (global, project or federated).",
)
@click.option(
    "--key",
    default=None,
    help="Compact a single topic unconditionally (default: all stale topics).",
)
def compact_cmd(scope, key):
    """Compact wiki topics with the LLM compiler (repair sweep).

    Compiles every topic whose article changed since its last compile —
    the catch-all for background compiles that were dropped, timed out, or
    lost a concurrency race. Drives the locally installed coding-agent CLI
    (claude / codex / kiro-cli); requires no API key. Compiles run one at a
    time and can take a minute or two each.

    Acts immediately; there is no confirmation prompt.
    """
    if key is not None:
        key = _validate_key(key)

    svc = _get_memory_service()
    ctx = _cwd_context()
    scope_id = None
    if scope == MemoryScope.PROJECT.value:  # global and federated have no scope_id
        scope_id = svc.resolve_scope_id(scope, ctx)
        if scope_id is None:
            raise click.ClickException(f"could not resolve scope_id for scope '{scope}'")

    try:
        results = _run_async(svc.compact(scope=scope, scope_id=scope_id, key=key))
    except Exception as e:
        raise click.ClickException(f"compact failed: {e}")

    summary = results.pop("_summary", {})
    hints = results.pop("_hints", {})
    if not results:
        click.echo("Nothing to compact — all topics are up to date.")
        return
    for topic_key, status in sorted(results.items()):
        click.echo(f"{status:<22} {topic_key}")
        if topic_key in hints:
            click.echo(f"  {hints[topic_key]}")
    click.echo(f"\nSummary: {summary}")


@memory.command(name="heal")
@click.option(
    "--scope",
    # Only global/project are resolvable from cwd context here; session/agent
    # need a session_name/agent_profile that this CLI path cannot derive, so
    # offering them would only ever raise "could not resolve scope_id".
    type=click.Choice([MemoryScope.GLOBAL.value, MemoryScope.PROJECT.value], case_sensitive=False),
    default="project",
    show_default=True,
    help="Scope to heal (global or project).",
)
@click.option(
    "--apply",
    "do_apply",
    is_flag=True,
    default=False,
    help="Apply mutations. Without this flag, prints a dry-run plan only.",
)
@click.option(
    "--aggressive",
    is_flag=True,
    default=False,
    help="Enable destructive poison_frequency healing (requires --apply too).",
)
@click.option(
    "--issue-type",
    "issue_type",
    type=click.Choice(
        ["orphan_page", "contradiction", "stale_claim", "poison_frequency"],
        case_sensitive=False,
    ),
    default=None,
    help="Restrict healing to a single issue type.",
)
@click.option(
    "--format",
    "out_format",
    type=click.Choice(["table", "json"], case_sensitive=False),
    default="table",
    show_default=True,
    help="Output format.",
)
def heal_cmd(scope, do_apply, aggressive, issue_type, out_format):
    """Repair wiki lint findings.

    Covers orphan pages, contradictions, and stale claims.
    Dry-run by DEFAULT — prints what would change. Pass --apply to mutate.
    poison_frequency healing additionally requires --aggressive.
    graph_density is flag-only and never mutated.
    """
    import json as _json

    from cli_agent_orchestrator.services import settings_service, wiki_healer
    from cli_agent_orchestrator.services.wiki_lint import run_lint

    is_json = out_format.lower() == "json"
    if not settings_service.is_memory_lint_enabled():
        message = (
            "Memory lint is disabled by configuration "
            "(memory.lint_enabled=false or CAO_MEMORY_LINT_ENABLED=false)."
        )
        if is_json:
            click.echo(message, err=True)
            click.echo(_json.dumps({"disabled": True, "message": message}, indent=2))
        else:
            click.echo(message)
        return

    svc = _get_memory_service()
    ctx = _cwd_context()

    scope_id = None
    if scope != MemoryScope.GLOBAL.value:
        scope_id = svc.resolve_scope_id(scope, ctx)
        if scope_id is None:
            raise click.ClickException(f"could not resolve scope_id for scope '{scope}'")

    project_hash = scope_id or "unknown"

    try:
        issues = _run_async(run_lint(project_hash, scope=scope))
    except Exception as e:
        raise click.ClickException(f"lint run failed: {e}")

    if issue_type is not None:
        issues = [i for i in issues if i.issue_type == issue_type]

    try:
        report = _run_async(
            wiki_healer.heal(
                issues,
                scope=scope,
                scope_id=scope_id,
                apply=do_apply,
                aggressive=aggressive,
            )
        )
    except wiki_healer.HealConflictError as e:
        raise click.ClickException(str(e))
    except Exception as e:
        raise click.ClickException(f"heal failed: {e}")

    if is_json:
        payload = {
            "scope": report.scope,
            "scope_id": report.scope_id,
            "apply": report.apply,
            "aggressive": report.aggressive,
            "dry_run_summary": report.dry_run_summary,
            "truncated_by_type": report.truncated_by_type,
            "truncated_run_level": report.truncated_run_level,
            "total_suppressed": report.total_suppressed,
            "actions": [
                {
                    "issue_type": a.issue_type,
                    "key": a.key,
                    "related_key": a.related_key,
                    "description": a.description,
                    "status": a.status,
                }
                for a in report.actions
            ],
        }
        click.echo(_json.dumps(payload, indent=2))
        return

    if report.dry_run_summary:
        click.echo(report.dry_run_summary)
    if not report.actions:
        click.echo("Nothing to heal.")
        return
    header = f"{'STATUS':<10} {'TYPE':<22} {'KEY':<30} DESCRIPTION"
    click.echo(header)
    click.echo("-" * len(header))
    for a in report.actions:
        click.echo(f"{a.status:<10} {a.issue_type:<22} {a.key:<30} {a.description}")
    if report.total_suppressed:
        click.echo(
            f"\n{report.total_suppressed} action(s) suppressed by caps "
            f"(by type: {report.truncated_by_type}, run-level: {report.truncated_run_level})."
        )


# ---------------------------------------------------------------------------
# Archive export/import (#345 D6) — direct MemoryService calls like siblings
# ---------------------------------------------------------------------------

_PRIVATE_SCOPES = (MemoryScope.SESSION.value, MemoryScope.AGENT.value)


def _resolve_export_scope_id(svc: MemoryService, scope: str) -> "str | None":
    """Resolve scope_id for export. Project binds to the CLI's cwd (D5)."""
    if scope == MemoryScope.PROJECT.value:
        scope_id = svc.resolve_scope_id(scope, _cwd_context())
        if scope_id is None:
            raise click.ClickException(f"could not resolve scope_id for scope '{scope}'")
        return scope_id
    return None


@memory.command(name="export")
@click.option(
    "--format",
    "fmt",
    default=MEMORY_ARCHIVE_DEFAULT_FORMAT,
    show_default=True,
    help="Archive format (registry-backed; 'okf' today).",
)
@click.option(
    "--scope",
    type=click.Choice([s.value for s in MemoryScope], case_sensitive=False),
    required=True,
    help="Scope to export (one bundle per scope).",
)
@click.option(
    "-o",
    "--output",
    "output",
    required=True,
    help="Destination directory, or a .tar.gz file path.",
)
@click.option(
    "--include-private",
    is_flag=True,
    default=False,
    help="Required to export the private session/agent scopes.",
)
@click.option("--include-history", is_flag=True, default=False, help="Emit history/<key>.md files.")
@click.option(
    "--redact",
    is_flag=True,
    default=False,
    help="Redact secret matches instead of skipping the topic.",
)
@click.option(
    "--prune",
    is_flag=True,
    default=False,
    help="Delete destination topics no longer in the scope (directory output only).",
)
def export_cmd(fmt, scope, output, include_private, include_history, redact, prune):
    """Export a memory scope as an archive bundle.

    The default format is an OKF directory.
    """
    # Private-scope gate (D5): whole-command error BEFORE any write.
    if scope in _PRIVATE_SCOPES and not include_private:
        raise click.ClickException(
            f"scope '{scope}' holds private working state; pass --include-private to export it"
        )

    svc = _get_memory_service()
    scope_id = _resolve_export_scope_id(svc, scope)

    try:
        if output.endswith(".tar.gz"):
            from cli_agent_orchestrator.services.memory_archive import get_backend
            from cli_agent_orchestrator.services.memory_archive.okf import export_bundle_to_tar

            backend = get_backend(fmt)(svc)
            report = export_bundle_to_tar(
                backend,
                scope,
                scope_id,
                Path(output),
                include_history=include_history,
                redact=redact,
            )
        else:
            report = svc.export_memories(
                fmt,
                scope,
                scope_id,
                Path(output),
                include_history=include_history,
                redact=redact,
                prune=prune,
            )
    except ValueError as e:
        raise click.ClickException(str(e))

    click.echo(f"Exported scope '{scope}' to {output}")
    click.echo(
        f"  exported: {report.exported}  unchanged: {report.unchanged}  "
        f"skipped (secret): {report.skipped_secret}  redacted: {report.redacted}  "
        f"pruned: {report.pruned}  links dropped: {report.links_dropped}"
    )
    for key, patterns in sorted(report.skip_reasons.items()):
        click.echo(f"  skipped '{key}': matched {', '.join(patterns)}")
    if report.incomplete_history:
        click.echo(f"  history may be incomplete: {len(report.incomplete_history)}")
        for rel_path, hint in sorted(report.incomplete_history.items()):
            click.echo(f"  '{_safe_report_name(rel_path)}': {hint}")


@memory.command(name="import")
@click.argument("path")
@click.option(
    "--format",
    "fmt",
    default=MEMORY_ARCHIVE_DEFAULT_FORMAT,
    show_default=True,
    help="Archive format (registry-backed; 'okf' or 'claude_code_auto_memory').",
)
@click.option(
    "--scope",
    # D5: global/project/federated only — agent is banned outright and
    # session is not offered (bulk-writing a private tier is the exact
    # cross-scope contamination store()'s guard prevents).
    type=click.Choice(
        [MemoryScope.GLOBAL.value, MemoryScope.PROJECT.value, MemoryScope.FEDERATED.value],
        case_sensitive=False,
    ),
    required=True,
    help="Target scope (required — bundles carry no scope).",
)
@click.option(
    "--conflict",
    type=click.Choice(["skip", "replace", "merge"], case_sensitive=False),
    default="skip",
    show_default=True,
    help="Policy when a key already exists in the target scope.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Full parse/validate/secret pipeline, report only — no writes.",
)
def import_cmd(path, fmt, scope, conflict, dry_run):
    """Import an archive bundle directory into a memory scope.

    --conflict replace overwrites existing keys in the target scope.

    Acts immediately; there is no confirmation prompt.
    """
    svc = _get_memory_service()
    try:
        report = svc.import_memories(
            fmt,
            Path(path),
            target_scope=scope,
            conflict_policy=conflict,
            dry_run=dry_run,
            terminal_context=_cwd_context(),
        )
    except (ValueError, MemoryDisabledError, PermissionError) as e:
        raise click.ClickException(str(e))

    mode = "DRY RUN — nothing written" if report.dry_run else "Imported"
    dest = report.target_scope + (
        f" (scope_id: {report.target_scope_id})" if report.target_scope_id else ""
    )
    click.echo(f"{mode}: {path} -> scope {dest}")
    click.echo(
        f"  imported: {report.imported}  replaced: {report.replaced}  "
        f"merged: {report.merged}  skipped (conflict): {report.skipped_conflict}  "
        f"rejected: {report.rejected}"
    )
    click.echo(
        f"  see-also links dropped: {report.see_also_dropped}  "
        f"bodies escaped: {report.bodies_escaped}  "
        f"timestamps clamped: {report.timestamps_clamped}"
    )
    if fmt == "claude_code_auto_memory":
        click.echo(
            f"  parsed: {report.parsed}  duplicates: {report.duplicates}  "
            f"skipped (file count limit exceeded): {report.skipped_limit}"
        )
        for rel, action in sorted(report.actions.items()):
            origin = (
                " (origin=provider_import)"
                if action.startswith(("imported", "would_import"))
                else ""
            )
            click.echo(f"  {_safe_report_name(rel)}: {action}{origin}")
    for rel, reason in sorted(report.errors.items()):
        click.echo(f"  rejected '{_safe_report_name(rel)}': {reason}")
    if fmt == "okf":
        # Lossy by design; one line each, only when something was not carried (#1859).
        created_not_carried = getattr(report, "created_not_carried", 0)
        if created_not_carried:
            click.echo(f"  created dates not carried: {created_not_carried}")
        history_not_imported = getattr(report, "history_not_imported", 0)
        if history_not_imported:
            click.echo(f"  history files not imported: {history_not_imported}")
        for rel, warning in sorted(getattr(report, "warnings", {}).items()):
            click.echo(f"  warning '{_safe_report_name(rel)}': {warning}")


def _resolve_profile_path(agent_name: str) -> Path:
    """Locate the writable profile .md file for ``agent_name``.

    Searches the configured agent dirs (flat ``<name>.md`` and nested
    ``<name>/agent.md`` layouts, same order as profile loading). The built-in
    package store is deliberately NOT searched: promotion mutates files, and
    installed-package contents are not a writable store — copy the profile
    into an agent dir first.
    """
    from cli_agent_orchestrator.utils import agent_profiles

    if agent_profiles.routes_to_ephemeral_store(agent_name):
        raise click.ClickException(f"Reserved ephemeral profile name: {agent_name}")

    from cli_agent_orchestrator.services.settings_service import (
        get_extra_agent_dirs,
        usable_agent_dirs,
    )

    # usable_agent_dirs, not get_agent_dirs: promotion writes to the file it
    # finds, and a blank or relative setting would make the working directory a
    # search root (see settings_service.usable_agent_dirs).
    search_dirs = list(dict.fromkeys(usable_agent_dirs().values())) + list(get_extra_agent_dirs())
    for dir_path in search_dirs:
        base = Path(dir_path)
        for candidate in (base / f"{agent_name}.md", base / agent_name / "agent.md"):
            if candidate.is_file():
                return candidate
    raise click.ClickException(
        f"No writable profile found for agent '{agent_name}' in configured agent dirs. "
        "Built-in profiles cannot be promoted into — copy the profile into an agent "
        "directory first."
    )


def _reject_builtin_profile_path(path: Path) -> None:
    """Refuse promotion into the built-in package agent store.

    The default lookup (``_resolve_profile_path``) never returns built-in
    profiles, but ``--profile-path`` accepts any existing file — without
    this check the explicit route could mutate a bundled package profile,
    which is not a writable store (edits are shared by every session and
    silently lost on upgrade).
    """
    import cli_agent_orchestrator.agent_store as _agent_store_pkg

    try:
        # __path__ covers namespace/multiplexed layouts where
        # ``str(resources.files(...))`` is not a usable filesystem path.
        store_roots = [Path(p).resolve() for p in _agent_store_pkg.__path__]
    except Exception:  # pragma: no cover — non-filesystem package layouts
        return
    resolved = path.resolve()
    for store_root in store_roots:
        try:
            resolved.relative_to(store_root)
        except ValueError:
            continue
        raise click.ClickException(
            f"Refusing to promote into built-in package profile: {path}. "
            "Built-in profiles are not a writable store — copy the profile into "
            "an agent directory first."
        )


@memory.command(name="promote")
@click.argument("agent_name")
@click.option(
    "--apply",
    "do_apply",
    is_flag=True,
    default=False,
    help="Apply the promotion. Without this flag, prints a dry-run plan only.",
)
@click.option(
    "--min-recalls",
    type=click.IntRange(min=1),
    default=None,
    help="Minimum recall count for a lesson to qualify (default: 3).",
)
@click.option(
    "--profile-path",
    type=click.Path(path_type=Path),
    default=None,
    help="Explicit profile .md path (overrides agent-dir lookup).",
)
def promote_cmd(agent_name, do_apply, min_recalls, profile_path):
    """Promote AGENT_NAME's reinforced lessons.

    Reads agent-scope memories (feedback/project types) recalled at least
    --min-recalls times and writes them as itemized entries in the profile's
    delimited '## Learned Patterns' block. Dry-run by DEFAULT — pass --apply
    to mutate. Requires memory.instruction_promotion_enabled=true.
    """
    from cli_agent_orchestrator.services.learned_patterns import MAX_LESSONS
    from cli_agent_orchestrator.services.promotion_service import (
        DEFAULT_MIN_ACCESS_COUNT,
        PromotionDisabledError,
        PromotionService,
    )

    target = profile_path if profile_path is not None else _resolve_profile_path(agent_name)
    if not target.is_file():
        raise click.ClickException(f"Profile file not found: {target}")
    # The default lookup never returns built-in profiles; enforce the same
    # refusal on the explicit --profile-path route.
    _reject_builtin_profile_path(target)

    svc = PromotionService()
    plan = svc.plan(
        agent_profile=agent_name,
        profile_path=target,
        min_access_count=min_recalls if min_recalls is not None else DEFAULT_MIN_ACCESS_COUNT,
    )

    if plan.empty:
        click.echo(f"No promotable lessons for '{agent_name}' (profile: {target}).")
        return

    click.echo(f"Promotion plan for '{agent_name}' -> {target}:")
    for cand in plan.candidates:
        click.echo(f"  [{cand.action}] {cand.key} (recalled {cand.access_count}x)")
        click.echo(f"      {cand.text}")

    if not do_apply:
        click.echo("\nDRY RUN — nothing written. Pass --apply to promote.")
        return

    try:
        report = svc.apply(plan)
    except PromotionDisabledError as e:
        raise click.ClickException(str(e))

    click.echo(
        f"\nPromoted: added={len(report.added)} updated={len(report.updated)} "
        f"skipped={len(report.skipped)}"
    )
    if report.skipped:
        click.echo(f"  skipped (at {MAX_LESSONS}-lesson cap): {', '.join(report.skipped)}")


# --------------------------------------------------------------------------- #
# Relationship review surface (issue #511, U7). Thin adapter over the single
# MemoryRelationshipService — list proposals, inspect endpoints + provenance,
# promote/reject. No SQL here (FR-2.1). Content-free output (NFR-1.7).
# --------------------------------------------------------------------------- #


def _relationship_service():
    from cli_agent_orchestrator.services.memory_relationship_service import (
        MemoryRelationshipService,
    )

    return MemoryRelationshipService()


def _resolve_cli_scope_id(svc, scope: str):
    """Resolve scope_id from the current terminal context (matches other memory
    commands). Returns None for global/federated."""
    terminal_context = {"cwd": os.path.realpath(os.getcwd())}
    try:
        return svc.resolve_scope_id(scope, terminal_context=terminal_context)
    except Exception:
        return None


@memory.group(name="relationships")
def relationships():
    """Inspect and curate typed memory relationships."""


@relationships.command(name="list")
@click.option("--scope", default="global", help="Scope (default: global).")
@click.option("--scope-id", default=None, help="Explicit scope_id (else resolved from cwd).")
@click.option("--source-key", default=None, help="Filter to one source memory key.")
@click.option(
    "--status", "status_filter", default=None, help="Filter by status (default: active only)."
)
@click.option("--stale", is_flag=True, default=False, help="Only stale edges.")
@click.option("--format", "out_format", type=click.Choice(["table", "json"]), default="table")
def relationships_list(scope, scope_id, source_key, status_filter, stale, out_format):
    """List relationships (default: active). Use --status proposal to review the
    proposal queue."""
    import json as _json

    msvc = _get_memory_service()
    sid = scope_id if scope_id is not None else _resolve_cli_scope_id(msvc, scope)
    rsvc = _relationship_service()
    dtos = rsvc.list_relationships(
        scope,
        sid,
        source_key,
        status=status_filter,
        stale_only=stale,
        include_non_active=status_filter is not None,
    )
    if out_format == "json":
        click.echo(_json.dumps([d.to_dict() for d in dtos], indent=2))
        return
    if not dtos:
        click.echo("No relationships found.")
        return
    click.echo(f"{'ID':36}  {'TYPE':13}  {'ORIGIN':18}  {'STATUS':9}  STALE  SOURCE -> TARGET")
    for d in dtos:
        click.echo(
            f"{d.id:36}  {d.type:13}  {d.origin:18}  {d.status:9}  "
            f"{'yes' if d.stale else 'no':5}  {d.source_key} -> {d.target_key}"
        )


@relationships.command(name="inspect")
@click.argument("relationship_id")
@click.option("--format", "out_format", type=click.Choice(["table", "json"]), default="table")
def relationships_inspect(relationship_id, out_format):
    """Show one relationship in full.

    Prints its endpoints, provenance, status, and timestamps.
    """
    import json as _json

    rsvc = _relationship_service()
    dto = rsvc.get(relationship_id)
    if dto is None:
        raise click.ClickException(f"relationship not found: {relationship_id}")
    if out_format == "json":
        click.echo(_json.dumps(dto.to_dict(), indent=2))
        return
    for k, v in dto.to_dict().items():
        click.echo(f"{k:18}: {v}")


@relationships.command(name="promote")
@click.argument("relationship_id")
def relationships_promote(relationship_id):
    """Promote a proposal to active."""
    rsvc = _relationship_service()
    try:
        dto = rsvc.promote(relationship_id)
    except ValueError as e:
        raise click.ClickException(str(e))
    click.echo(f"{dto.id}: status -> {dto.status}")


@relationships.command(name="reject")
@click.argument("relationship_id")
def relationships_reject(relationship_id):
    """Reject a proposal."""
    rsvc = _relationship_service()
    try:
        dto = rsvc.reject(relationship_id)
    except ValueError as e:
        raise click.ClickException(str(e))
    click.echo(f"{dto.id}: status -> {dto.status}")
