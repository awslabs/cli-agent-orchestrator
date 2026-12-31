"""Evidence for files declared by a Python workflow step (#639).

Each request owns one record. Only the digests identify files. The redacted names
are for display, never paths to open. Replay reads the current call's declarations
under the same root and file limits as the completion check.
"""

import os
from typing import Annotated, Literal, NoReturn

from pydantic import BaseModel, Field, ValidationError

from cli_agent_orchestrator.models.workflow_runtime import ProducedFile
from cli_agent_orchestrator.services import workflow_journal
from cli_agent_orchestrator.services.done_checks import (
    MAX_ARTIFACT_BYTES,
    MAX_LEAVES,
    canonical_hash,
    read_facts,
    validate_check,
)
from cli_agent_orchestrator.services.secret_gate import redact_secrets
from cli_agent_orchestrator.services.workflow_errors import HaltRule, RecoveryDecisionRequired
from cli_agent_orchestrator.utils.path_validation import resolve_and_validate_path

Digest = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]


def _key(directory: str, path: str) -> str:
    return canonical_hash(
        {"directory": directory, "path": os.path.realpath(os.path.join(directory, path))}
    )


class FileEffect(BaseModel):
    path: str
    before: Digest | None
    sha256: Digest | None = None
    size: int | None = Field(default=None, gt=0, le=MAX_ARTIFACT_BYTES)


class StepEffects(BaseModel):
    version: Literal[1]
    files: dict[Digest, FileEffect] = Field(default_factory=dict, max_length=MAX_LEAVES)
    # The number of settled attempts in this run at each boundary. Keep the
    # original position across reruns so a new draft cannot supersede an old edit.
    first: int = Field(default=0, ge=0)
    started: int | None = Field(default=None, ge=0)
    settled: int | None = None

    def declare(self, directory: str, snapshot: list[tuple[dict, dict]]) -> None:
        for check, baseline in snapshot:
            path = check["path"]
            display = redact_secrets(path)[0].encode(errors="replace").decode()
            self.files[_key(directory, path)] = FileEffect(path=display, before=baseline["sha256"])

    def observe(self, directory: str, path: str, facts: dict) -> bool:
        file = self.files.get(_key(directory, path))
        if file is None:
            return False  # a symlink changed targets while the agent ran
        file.size, file.sha256 = facts["size"], facts["sha256"]
        return True

    @classmethod
    def parse(cls, raw: str | None) -> "StepEffects | None":
        try:
            return cls.model_validate_json(raw, strict=True) if raw is not None else None
        except ValidationError:
            return None

    def summary(self) -> list[ProducedFile] | None:
        if self.settled is None:
            return None
        files = []
        for file in self.files.values():
            if file.size is None or file.sha256 is None or os.path.isabs(file.path):
                return None
            files.append(ProducedFile(path=file.path, size=file.size))
        return files or None


def observed_files(raw: str | None) -> list[ProducedFile] | None:
    effects = StepEffects.parse(raw)
    return effects.summary() if effects else None


def _halt(step_id: str, reason: str, rule: HaltRule = HaltRule.PRODUCES_UNVERIFIABLE) -> NoReturn:
    raise RecoveryDecisionRequired(step_id=step_id, rule=rule, reason=reason)


def _writers(
    run_id: str, step_id: str, keys: set[str], expected: str
) -> dict[str, tuple[str, StepEffects]]:
    """A concurrent writer matters only if it claims one of these files."""
    rows = workflow_journal.get_effects(run_id)
    if (
        step_id not in rows
        or rows[step_id][1] != expected
        or rows[step_id][0] == "rerun_authorized"
    ):
        _halt(step_id, "the recorded step changed during replay")
    writers = {}
    for writer, (state, raw) in rows.items():
        if state == "rerun_authorized":
            # Its predecessor still has to be intact for this new attempt.
            continue
        effects = StepEffects.parse(raw)
        if effects is None or not effects.files:
            _halt(writer, "the stored file evidence is unreadable")
        if writer != step_id and state == "replay_authorized" and effects.settled is None:
            # Accepting a failed attempt does not make it a successful writer.
            continue
        if writer == step_id and effects.files.keys() != keys:
            _halt(step_id, "the recorded files do not match the step directory and declaration")
        if keys.intersection(effects.files):
            writers[writer] = state, effects
    return writers


def _last_writer(
    writers: dict[str, tuple[str, StepEffects]], key: str, label: str
) -> tuple[str, FileEffect]:
    """Require consecutive, non-overlapping versions of this one file."""
    chain = [(step, effects) for step, (_, effects) in writers.items() if key in effects.files]
    chain.sort(key=lambda pair: (pair[1].first, pair[1].started or 0))
    previous = None
    last = 0
    for owner, effects in chain:
        file = effects.files[key]
        if (
            effects.started is None
            or effects.settled is None
            or effects.settled <= effects.started
            or effects.started < last
            or file.sha256 is None
            or file.size is None
            or (previous is not None and previous != file.before)
        ):
            _halt(owner, f"cannot establish the last writer of {label}")
        previous, last = file.sha256, effects.settled
    return owner, file


def verify_replay(
    run_id: str, step_id: str, paths: list[str], working_directory: str | None, expected: str
) -> None:
    """Check only the final version of each file before serving a saved result. Blocking I/O."""
    try:
        if working_directory is None:
            raise ValueError
        directory = resolve_and_validate_path(working_directory, description="Working directory")
    except (OSError, ValueError):
        _halt(step_id, "the step directory is unavailable", HaltRule.PRODUCES_UNREADABLE)

    keys = {}
    for index, path in enumerate(paths):
        check = {"kind": "artifact_present@1", "path": path, "min_bytes": 1}
        try:
            validate_check(check, directory)
        except (OSError, ValueError):
            _halt(step_id, f"produces[{index}] cannot be read", HaltRule.PRODUCES_UNREADABLE)
        keys[_key(directory, path)] = index, check

    writers = _writers(run_id, step_id, set(keys), expected)
    if writers[step_id][0] == "replay_authorized":
        # A skip accepts the saved outcome for this drive, including a failed
        # attempt. The gate has already checked the declaration and envelope.
        return
    for key, (index, check) in keys.items():
        label = f"step '{step_id}' produces[{index}]"
        owner, file = _last_writer(writers, key, label)
        if writers[owner][0] == "replay_authorized":
            continue
        facts = read_facts(check, directory, None, "")
        if facts is None:
            _halt(owner, f"{label} cannot be read", HaltRule.PRODUCES_UNREADABLE)
        if not facts["exists"]:
            _halt(owner, f"{label} is missing", HaltRule.PRODUCES_MISSING)
        if (facts["size"], facts["sha256"]) != (file.size, file.sha256):
            _halt(owner, f"{label} changed after completion", HaltRule.PRODUCES_CHANGED)
    if writers != _writers(run_id, step_id, set(keys), expected):
        _halt(step_id, "the recorded writers changed during replay")
