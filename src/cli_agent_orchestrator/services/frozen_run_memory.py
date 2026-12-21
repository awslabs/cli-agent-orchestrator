"""Resolve script-run memory at admission and persist only its redacted terminal copy.

The run row holds a digest before approval. Until the first terminal, the resolved content
is process-local; after a restart a pre-create guard re-resolves and refuses a changed digest.
The first terminal persists the bounded, redacted manifest record before injection. Every
terminal then receives the stored copy, never the raw resolution. A failed persist withholds
the block. Older script rows without an admission digest retain their historical lazy fill.
YAML and non-workflow terminals retain their live injection paths.
"""

import hashlib
import json
import logging
from typing import Optional

from cli_agent_orchestrator.services import execution_manifest, workflow_journal

logger = logging.getLogger(__name__)

MEMORY_SOURCE_CURATED = "cao-memory:curated"
MEMORY_SOURCE_ADMISSION = "cao-memory:admission"
_admission_blocks: dict[str, str] = {}


class MemoryChangedError(Exception):
    """The run's admission memory can no longer be reconstructed safely."""


def digest(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def resolve_at_admission(root: str) -> str:
    from cli_agent_orchestrator.services.memory_gateway import memory_context_for_run

    try:
        return memory_context_for_run(root)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "admission memory unavailable; run proceeds without memory (%s)", type(exc).__name__
        )
        return ""


def hold_admission(run_id: str, content: str) -> None:
    _admission_blocks[run_id] = content


def clear_admission(run_id: str) -> None:
    _admission_blocks.pop(run_id, None)


def _get_run_or_refuse(run_id: str) -> Optional[workflow_journal.RunRow]:
    try:
        return workflow_journal.get_run(run_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "run journal unreadable before terminal creation for run %s (%s)",
            run_id,
            type(exc).__name__,
        )
        raise MemoryChangedError(
            "Run admission memory could not be checked: the run journal could not be read; "
            "no terminal was created. "
            f"Run `cao workflow resume {run_id} --decide <step_id>=rerun` to retry the step; "
            "if it keeps failing, start a new run."
        ) from exc


def check_before_create(run_id: Optional[str]) -> None:
    if not run_id:
        return
    row = _get_run_or_refuse(run_id)
    if row is None or row.memory_digest is None:
        return
    if row.manifest_json is None:
        return
    envelope = execution_manifest.parse(row.manifest_json)
    if envelope is None:
        raise MemoryChangedError(
            "Run admission memory manifest is unreadable; no terminal was created. "
            "Start a new run."
        )
    if envelope.memory.source or run_id in _admission_blocks:
        return
    if row.memory_digest == digest(""):
        return
    latest = _get_run_or_refuse(run_id)
    if latest is not None and latest.manifest_json != row.manifest_json:
        latest_envelope = execution_manifest.parse(latest.manifest_json)
        if latest_envelope is not None and latest_envelope.memory.source:
            return
    from cli_agent_orchestrator.services.settings_service import is_memory_enabled

    if not is_memory_enabled():
        return
    try:
        root = json.loads(row.spec_snapshot)["working_directory"]
        from cli_agent_orchestrator.services.memory_gateway import memory_context_for_run

        content = memory_context_for_run(root)
    except Exception as exc:  # noqa: BLE001
        raise MemoryChangedError(
            "Run admission memory could not be re-resolved; no terminal was created. "
            f"Run `cao workflow resume {run_id} --decide <step_id>=rerun` to retry the step; "
            "if it keeps failing, start a new run."
        ) from exc
    if digest(content) != row.memory_digest:
        raise MemoryChangedError(
            "Run admission memory changed since admission; no terminal was created. "
            "Start a new run."
        )
    hold_admission(run_id, content)


def _resolve_live(terminal_id: str, task_description: str) -> str:
    """Resolve memory the same way the live injection path does.

    Deliberately the SAME call ``terminal_service.inject_memory_context`` makes, including the
    200-character v1 or 1,000-character v2 task-description slice: this unit changes WHEN
    memory is resolved, never WHAT
    resolution means. A separate resolution path here would make a replayed run's context differ from
    a live one for reasons unrelated to freezing. This includes errors: this function does not catch
    anything a remote owner can raise, because its caller, ``frozen_memory_for``, wraps the call in the
    same try/except the live path already applies before persisting or returning.
    """
    from cli_agent_orchestrator.services.memory_gateway import memory_context_for_terminal
    from cli_agent_orchestrator.services.settings_service import get_memory_injection_v2_settings

    length = 1000 if get_memory_injection_v2_settings()["mode"] == "v2" else 200
    return memory_context_for_terminal(terminal_id, task_description=task_description[:length])


def frozen_memory_for(
    run_id: Optional[str], terminal_id: str, task_description: str = ""
) -> Optional[str]:
    """The memory block this run's terminals must be given, or ``None`` for "resolve live".

    ``None`` means the caller should pass nothing to ``send_input`` and let today's live path run —
    which is the correct answer for a non-workflow terminal, for a YAML run, or for a run with no
    readable manifest. ``""`` means a known script run has lost its row, its journal read failed, the
    local memory switch is off, its memory block could not be persisted, or resolving memory through
    the owner failed (unreachable, an HTTP error, or memory disabled on the owner); the caller must
    supply that empty block to prevent the terminal's live-memory fallback.

    TOTAL: never raises. A workflow step must not fail because a memory block could not be frozen or
    because the remote owner it must ask could not answer; the worst outcome here is a run that
    proceeds without memory, which is visible in the manifest.
    """
    if not run_id:
        # Not a workflow terminal. Today's behaviour, untouched — C-1.
        return None

    try:
        row = workflow_journal.get_run(run_id)
    except Exception as e:  # noqa: BLE001 — a journal fault must not fail the step
        from cli_agent_orchestrator.services.workflow_service import run_registry

        if getattr(run_registry.get(run_id), "tier", None) == "script":
            logger.warning("frozen memory: could not read run '%s'; memory withheld: %s", run_id, e)
            return ""
        logger.warning("frozen memory: could not read run '%s' (resolving live): %s", run_id, e)
        return None

    if row is None:
        from cli_agent_orchestrator.services.workflow_service import run_registry

        # None selects LIVE memory. A known script run whose durable admission
        # state is missing must instead supply an explicit empty block.
        if getattr(run_registry.get(run_id), "tier", None) == "script":
            logger.warning("frozen memory: run '%s': run row missing; memory withheld", run_id)
            return ""
        return None

    if row.manifest_json is None:
        # A YAML run never freezes a manifest, and a script run whose freeze failed has none either.
        # Both mean "there is nothing frozen to honour", which is not the same as "no memory".
        return "" if row.memory_digest is not None else None

    envelope = execution_manifest.parse(row.manifest_json)
    if envelope is None:
        logger.warning(
            "frozen memory: run '%s' has an unreadable manifest (resolving live)", run_id
        )
        return "" if row.memory_digest is not None else None

    while True:
        if envelope.memory.source:
            # ``source`` is the durable resolved flag. Content may legitimately be "", and the
            # hash is always populated even before the lazy fill, so neither can identify a fill.
            return envelope.memory.content

        if row.memory_digest is not None:
            from cli_agent_orchestrator.services.settings_service import is_memory_enabled

            if not is_memory_enabled() or row.memory_digest == digest(""):
                return ""
            resolved = _admission_blocks.get(run_id)
            if resolved is None:
                try:
                    latest = workflow_journal.get_run(run_id)
                except Exception:  # noqa: BLE001
                    return ""
                if latest is not None and latest.manifest_json is not None:
                    latest_envelope = execution_manifest.parse(latest.manifest_json)
                    if latest_envelope is not None and latest_envelope.memory.source:
                        return latest_envelope.memory.content
                return ""
            if digest(resolved) != row.memory_digest:
                return ""
            source = MEMORY_SOURCE_ADMISSION
        else:
            from cli_agent_orchestrator.services.settings_service import is_memory_enabled

            if not is_memory_enabled():
                # The operator's local kill switch binds this path too (terminal_service.py:455).
                # Withhold the owner's block without ever calling it — an unused block is sensitive
                # text kept for no reason — and fall through to the normal persist path below, which
                # is what the local curator does (`memory_service.py:4842`).
                resolved = ""
                source = MEMORY_SOURCE_CURATED
            else:
                try:
                    resolved = _resolve_live(terminal_id, task_description)
                except (
                    Exception
                ) as e:  # noqa: BLE001 — TOTAL: a resolution fault must not fail the step
                    logger.warning(
                        "frozen memory: could not resolve memory for run '%s'; the run proceeds with NO "
                        "memory: %s",
                        run_id,
                        e,
                    )
                    return ""
                source = MEMORY_SOURCE_CURATED

        filled = execution_manifest.with_memory(envelope, content=resolved, source=source)

        try:
            persisted = workflow_journal.compare_and_set_run_manifest(
                run_id, row.manifest_json, execution_manifest.serialise(filled)
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "frozen memory: could not record the resolved block for run '%s'; the run proceeds "
                "with NO memory rather than using memory the manifest does not record: %s",
                run_id,
                e,
            )
            return ""

        if persisted:
            if row.memory_digest is not None:
                clear_admission(run_id)
            # The STORED copy — redacted, possibly truncated — so this run and every replay sees
            # the same bytes. Not `resolved`, which is the raw resolution.
            return filled.memory.content

        try:
            row = workflow_journal.get_run(run_id)
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "frozen memory: could not reload run '%s' after a competing fill; "
                "the run proceeds with NO memory: %s",
                run_id,
                e,
            )
            return ""

        if row is None or row.manifest_json is None:
            logger.warning(
                "frozen memory: run '%s' disappeared after a competing fill; "
                "the run proceeds with NO memory",
                run_id,
            )
            return ""

        envelope = execution_manifest.parse(row.manifest_json)
        if envelope is None:
            logger.warning("frozen memory: run '%s' has an unreadable manifest", run_id)
            return ""
