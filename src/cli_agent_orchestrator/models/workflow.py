"""Workflow spec domain model + grammar validation (issue #312, unit N1).

This module defines the native multi-agent workflow object: a trusted-author
YAML spec describing a DAG of agent steps. Bolt 1 ships only the *grammar* —
the Pydantic model, the aggregating ``validate_grammar`` model-validator, and
the non-raising ``validate_only`` service surface. It NEVER executes a spec.

Key invariants (see functional-design/business-rules.md):
- BR-1: spec name + every step id match ``WORKFLOW_NAME_RE``; step ids unique.
- BR-3: a construct being *reserved* (unit not shipped) is NEVER a grammar
  error. Reserved tagging is ``validate_only``'s job, surfaced honestly
  ("construct X is reserved (not built yet)") — never "X will run".
- BR-4: a loop step MUST declare all three guards (max_iterations, on_stall,
  on_no_progress) — a *structural* floor enforced now even though loop
  execution is N8.
- BR-6: ``output_schema``, if present, MUST be well-formed JSON-Schema
  (validated with the jsonschema library's own meta-schema — SD-3.1).
- BR-7: ``validate_grammar`` raises one aggregated ``ValueError`` (never
  fail-on-first); ``validate_only`` NEVER raises — it returns a
  ``ValidationResult``.

``NotBuiltYetError`` is *defined* here but RAISED only by the run engine (N5,
Bolt 3) when sequencing reaches a reserved construct. Bolt 1 never raises it.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, List, Literal, Optional, Set, Union, cast

import jsonschema  # type: ignore[import-untyped]  # no bundled stubs; meta-schema API is stable
import yaml
from pydantic import BaseModel, ConfigDict, Field, SkipValidation, model_validator

from cli_agent_orchestrator.constants import (
    WORKFLOW_FORMAT_VERSION,
    WORKFLOW_MAX_INPUTS,
    WORKFLOW_MAX_RETRIES,
    WORKFLOW_MAX_SPEC_BYTES,
    WORKFLOW_MAX_STEP_PARAMS,
    WORKFLOW_MAX_STEPS,
    WORKFLOW_NAME_RE,
    WORKFLOW_OUTPUT_SCHEMA_MAX_DEPTH,
    WORKFLOW_PLACEHOLDER_RE,
    WORKFLOW_SHIPPED_UNITS,
    WORKFLOW_STEP_PARAM_KEY_RE,
    WORKFLOW_STEP_PARAM_LINE_BREAK_RE,
    WORKFLOW_STEP_PARAM_VALUE_MAX_CHARS,
)
from cli_agent_orchestrator.models.kiro_engine import KiroEngine

# Re-exported from the light runtime module so existing
# ``from ...models.workflow import StepState / WorkflowIndexRow / ...`` call
# sites are unaffected. The DTOs themselves live in ``workflow_runtime`` (which
# imports no jsonschema/yaml) so the MCP server can consume ``ReturnAck`` without
# pulling this grammar module's heavy deps onto the HTTP seam.
from cli_agent_orchestrator.models.workflow_runtime import (  # noqa: F401
    RecoveryDecision,
    ReturnAck,
    RunState,
    RunStatus,
    StepOutputRecord,
    StepResult,
    StepState,
    StepStatus,
    WorkflowIndexRow,
    WorkflowRunResult,
    parse_decision,
)

logger = logging.getLogger(__name__)

# Compiled once at import; validate_grammar is a pure function of the spec.
_NAME_RE = re.compile(WORKFLOW_NAME_RE)
_PARAM_KEY_RE = re.compile(WORKFLOW_STEP_PARAM_KEY_RE)
_LINE_BREAK_RE = re.compile(WORKFLOW_STEP_PARAM_LINE_BREAK_RE)
_PLACEHOLDER_RE = re.compile(WORKFLOW_PLACEHOLDER_RE)
_WHITESPACE_RUN_RE = re.compile(r"\s+")


# ---------------------------------------------------------------------------
# Reserved-construct tier registry (BR-3) — the load-bearing rule
# ---------------------------------------------------------------------------
# Maps each construct token to the units-generation unit that *implements* its
# execution. A construct is "reserved" iff its implementing unit is not in
# WORKFLOW_SHIPPED_UNITS. ``sequential`` is the one executable mode (from N5);
# it has no entry here because it never tags reserved (its absence => shipped
# by definition once N5 lands; in Bolt 1 nothing executes, but a sequential-only
# spec is the canonical "pass" case per the Bolt-1 flag-flip test).
#
# ``assign`` and ``send_message`` are step ``call`` types. ``handoff`` (or no
# ``call``) is the only one the engine runs, so it has no entry; the other two
# validate as reserved and are refused at run start.
#
# ``when`` has no entry: the engine runs it (one comparison, see ``parse_condition``).
TIER_REGISTRY: Dict[str, str] = {
    "parallel": "N7",
    "pipeline": "N7",
    "loop": "N8",
    "until": "N8",
    "max_iterations": "N8",
    "on_stall": "N8",
    "on_no_progress": "N8",
    "rich_templating": "reserved",
    "assign": "reserved",
    "send_message": "reserved",
}


def is_reserved(construct: str) -> bool:
    """Return True if ``construct``'s implementing unit has NOT shipped yet.

    Determined solely by TIER_REGISTRY + WORKFLOW_SHIPPED_UNITS (constants.py)
    — deterministic, no env-dependent branching (REL-2/RD-3.1). An unknown
    construct (not in the registry) is treated as non-reserved.
    """
    unit = TIER_REGISTRY.get(construct)
    if unit is None:
        return False
    return unit not in WORKFLOW_SHIPPED_UNITS


# ---------------------------------------------------------------------------
# Enums / reserved vocabulary (defined here; animated by N5+)
# ---------------------------------------------------------------------------
class LoopGuard(str, Enum):
    """Loop guardrail vocabulary (FR-8.2). Validated structurally now (BR-4),
    enforced at run time by N8."""

    MAX_ITERATIONS = "max_iterations"
    ON_STALL = "on_stall"
    ON_NO_PROGRESS = "on_no_progress"
    UNTIL_SATISFIED = "until_satisfied"


class RecoveryPolicy(str, Enum):
    """What a step's author declares about re-running it (issue #583, FR-5/FR-7).

    A DECLARATION about the step, never a permission and never inferred (SR-2/SR-3):
    CAO has no mechanism to prove a step's external effects and is not required to.

    Absence is NOT a member — it is ``None`` (BR-1/BR-2). "Undeclared" and ``MANUAL``
    behave identically wherever the alternative is re-execution, and differently where a
    verified replay is available: ``MANUAL`` halts anyway because a human asked to see the
    step; undeclared replays, because replay executes nothing.
    """

    IDEMPOTENT = "idempotent"
    RECONCILE = "reconcile"
    MANUAL = "manual"


def parse_policy(value: Optional[str]) -> Optional[RecoveryPolicy]:
    """Parse a declared recovery policy. Total: returns or raises (INV-1).

    ``None``/``""`` -> ``None`` (not declared — a distinct state, NEVER coerced to
    ``MANUAL``, BR-2). Any other value must be one of the three; anything else raises
    ``ValueError`` so a typo becomes a 422 rather than a silent downgrade to undeclared
    (BR-3). No case-folding, no stripping, no aliasing (BR-4).

    NOTE ON REACHABILITY (TD-1): the run-step route does NOT call this — ``recovery`` is
    typed as the enum on ``RunStepRequest``, so Pydantic validates at the boundary. This
    function serves in-process callers.
    """
    if value is None or value == "":
        return None
    return RecoveryPolicy(value)


class NotBuiltYetError(Exception):
    """Raised by the run engine (N5+) when sequencing reaches a reserved
    construct whose implementing unit has not shipped.

    DEFINED in Bolt 1 (N1) so the vocabulary exists; NEVER raised here. Bolt 1
    only validates-and-stores reserved constructs; it never executes a spec.
    """


class StepParamError(ValueError):
    """A run refused at start because step params do not fit their profiles' declarations.

    Raised before any journal row is written, by ``start_run`` and by the submit
    route, from the errors ``services.step_params.check_step_params`` returns. Both
    run routes map it to 422 with the messages joined in ``detail``. A ``ValueError``
    subclass, so a caller that maps ``ValueError`` broadly still answers 4xx; the run
    routes catch it first.
    """

    def __init__(self, errors: List[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = list(errors)


class UpgradeRequired(ValueError):
    """A workflow file is in an older YAML format, so it cannot run until it is upgraded.

    Raised when a file is loaded for a run. The run routes map it to 409 ahead of their
    broad ``ValueError`` arm. A run snapshot is never refused this way: it is upgraded in
    memory (``spec_from_snapshot``), so a run journaled before an upgrade still resumes.
    """

    def __init__(self, name: str, from_version: int) -> None:
        super().__init__(
            f"workflow '{name}' uses YAML format {from_version}; this CAO runs format "
            f"{WORKFLOW_FORMAT_VERSION}. Upgrade it first: the Upgrade button on the "
            f"Workflows page, or `cao workflow upgrade {name}`."
        )
        self.name = name
        self.from_version = from_version


# ---------------------------------------------------------------------------
# Spec entities
# ---------------------------------------------------------------------------
class InputDecl(BaseModel):
    """A typed run-time input declaration (FR-1.5).

    A ``path``-typed input is validated by the shared path validator at run
    start (N5), never re-implemented here (project Mandated rule). Declared
    here so the model carries the contract.
    """

    type: Literal["string", "int", "bool", "path"]
    required: bool = False
    default: Optional[Union[str, int, bool]] = None


class NextCase(BaseModel):
    """One case of a step's ``next`` list: ``when`` and ``to``, or the closing ``else``.

    ``to`` and ``else`` name a step lower in the list. Written empty, they end the run.
    Written empty and left out are different: a ``when`` case must write ``to``, so a
    missing target is a validation error, never an accidental end. ``model_fields_set``
    tells the two apart.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True, serialize_by_alias=True)

    when: Optional[str] = None
    to: Optional[str] = None
    else_: Optional[str] = Field(default=None, alias="else")

    @property
    def is_else(self) -> bool:
        """Whether this is the ``else`` case: no ``when``, and ``else`` written."""
        return self.when is None and "else_" in self.model_fields_set

    @property
    def target(self) -> Optional[str]:
        """The step this case goes to, or ``None`` when it ends the run."""
        return self.else_ if self.is_else else self.to


#: A step's ``next``: a step id, a list of cases, or ``None`` (written empty), which ends
#: the run after the step.
StepNext = Optional[Union[str, List[NextCase]]]


class WorkflowStep(BaseModel):
    """A single agent step in a workflow DAG.

    The loop fields are reserved: they validate structurally, and a run that sets
    one is refused at start (``workflow_service._refuse_reserved_step_fields``).
    ``when`` runs the step only if one comparison against an earlier step's answer
    holds (``parse_condition``).

    ``call`` and ``params`` come from the workflow builder. Both are optional and
    default to ``None``, so a spec that omits them, and a run journaled before they
    existed, behaves exactly as before.

    ``next`` is required and has no default: every step says where the run goes after
    it. A key the model does not know is an error, so a typo such as ``whn:`` cannot
    quietly make a step run every time.
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    provider: str
    agent: str
    prompt: str
    engine: Optional[KiroEngine] = None
    output_schema: Optional[Dict[str, Any]] = None
    # Run the step only if this comparison holds: ``steps.<id>.output.<field>``, then one
    # of the operators in ``CONDITION_FORM`` (``==``, ``!=``, ``>``, ``>=``, ``<``,
    # ``<=``, ``contains`` or ``!contains``), then a value, against an earlier step's
    # answer (``parse_condition``). The engine decides before the step starts. A
    # false condition skips the step.
    when: Optional[str] = None
    # RESERVED loop fields (N8). Validate-but-inert; BR-4 requires all-three if any.
    # A run that sets one is refused at start, like a reserved ``call``.
    until: Optional[str] = None
    max_iterations: Optional[int] = None
    on_stall: Optional[str] = None
    on_no_progress: Optional[str] = None
    # Per-step failure policy (FR-5.3). Semantics are N5's.
    on_failure: Optional[Literal["halt", "continue"]] = None
    # Per-step run-failure retry budget (FR-5.3, B3-BR-3). Separate from
    # ``on_failure``: ``retries`` = how many EXTRA attempts on a run-failure
    # (None -> engine default of WORKFLOW_DEFAULT_STEP_RETRIES); ``on_failure`` =
    # what to do once attempts are exhausted. ``retries: 0`` => exactly one
    # attempt, no retry. Validated in ``validate_grammar`` (0..WORKFLOW_MAX_RETRIES).
    retries: Optional[int] = None
    # How the engine hands the step to its agent. ``None`` means ``handoff``, the
    # only call type the engine runs. ``assign`` and ``send_message`` are reserved:
    # they validate as ``pass_reserved`` and a run that uses them is refused before
    # any journal row exists.
    call: Optional[Literal["handoff", "assign", "send_message"]] = None
    # Literal per-step parameters, added to the end of the step prompt in declaration
    # order (``workflow_service._build_step_prompt``). Journaled in plaintext with the
    # spec snapshot, like inputs, so never a secret. ``SkipValidation`` keeps the
    # field type from rejecting a non-string value before ``validate_grammar`` runs:
    # the grammar check names the step and the key, aggregated with every other error
    # (BR-7), where a field error would say only "Input should be a valid string".
    params: Optional[SkipValidation[Dict[str, str]]] = None
    # Where the run goes after this step: a step id lower in the list, a list of cases
    # (the first ``when`` that holds, else the ``else``), or empty to end the run.
    # Required, with no default: ``next:`` written empty and ``next`` left out differ.
    next: StepNext

    def is_loop(self) -> bool:
        """True if this step declares ANY loop field (so BR-4 applies)."""
        return any(
            v is not None
            for v in (self.until, self.max_iterations, self.on_stall, self.on_no_progress)
        )


class WorkflowSpec(BaseModel):
    """A workflow spec aggregate root (C1).

    Construction triggers ``validate_grammar`` (a Pydantic ``mode="after"``
    model validator) which aggregates ALL structural violations into one
    ``ValueError`` (BR-7). Reserved-ness is NOT a grammar error (BR-3).

    The model is the current YAML format only. Older data reaches it through
    ``upgrade_spec_data`` first.
    """

    model_config = ConfigDict(extra="forbid")

    version: Literal[2]
    name: str
    description: str = ""
    mode: Literal["sequential", "parallel", "pipeline", "loop"] = "sequential"
    inputs: Dict[str, InputDecl] = Field(default_factory=dict)
    steps: List[WorkflowStep]

    @model_validator(mode="after")
    def validate_grammar(self) -> "WorkflowSpec":
        """Aggregate every structural/name/guard/schema violation, then raise
        one ``ValueError`` (BR-1/BR-4/BR-5/BR-6/BR-7).

        Pure function of the spec — no clock/random/network/FS. Same bytes =>
        same stably-ordered error set (RD-3.1). Reserved-ness is intentionally
        NOT checked here (BR-3); a ``mode: parallel`` spec passes this validator.
        """
        errors: List[str] = []

        # 1. Names (BR-1)
        if not _NAME_RE.fullmatch(self.name):
            errors.append(f"workflow name '{self.name}' is invalid (must match {WORKFLOW_NAME_RE})")
        seen: set[str] = set()
        for step in self.steps:
            if not _NAME_RE.fullmatch(step.id):
                errors.append(f"step id '{step.id}' is invalid (must match {WORKFLOW_NAME_RE})")
            if step.id in seen:
                errors.append(f"duplicate step id '{step.id}'")
            seen.add(step.id)

        # 2. Size caps (structural; byte cap is enforced pre-parse in validate_only)
        if len(self.steps) < 1:
            errors.append("workflow must declare at least one step")
        if len(self.steps) > WORKFLOW_MAX_STEPS:
            errors.append(f"workflow has {len(self.steps)} steps (max {WORKFLOW_MAX_STEPS})")
        if len(self.inputs) > WORKFLOW_MAX_INPUTS:
            errors.append(
                f"workflow declares {len(self.inputs)} inputs (max {WORKFLOW_MAX_INPUTS})"
            )

        # 3. Typed inputs (BR-5): default must match declared type.
        for key, decl in self.inputs.items():
            if decl.default is not None and not _default_matches_type(decl.default, decl.type):
                errors.append(
                    f"input '{key}': default {decl.default!r} does not match declared "
                    f"type '{decl.type}'"
                )

        # 4. output_schema well-formedness (BR-6/SD-3.1) + depth cap.
        for step in self.steps:
            if step.output_schema is not None:
                schema_error = _check_output_schema(step.output_schema)
                if schema_error is not None:
                    errors.append(f"step '{step.id}': {schema_error}")

        # 4b. Per-step retry budget (B3-BR-3): if present, must be an integer in
        # [0, WORKFLOW_MAX_RETRIES]. Omitted -> engine default (regression-safe:
        # a spec without ``retries`` parses exactly as before). ``bool`` is a
        # subclass of ``int`` so reject it explicitly (``retries: true`` is not 1).
        for step in self.steps:
            if step.retries is not None:
                if isinstance(step.retries, bool) or not isinstance(step.retries, int):
                    errors.append(
                        f"step '{step.id}': retries must be an integer "
                        f"(0..{WORKFLOW_MAX_RETRIES})"
                    )
                elif not (0 <= step.retries <= WORKFLOW_MAX_RETRIES):
                    errors.append(
                        f"step '{step.id}': retries {step.retries} out of range "
                        f"(0..{WORKFLOW_MAX_RETRIES})"
                    )

        # 4c. Per-step params: a mapping of at most WORKFLOW_MAX_STEP_PARAMS entries,
        # each key matching WORKFLOW_STEP_PARAM_KEY_RE and each value a single-line
        # string of at most WORKFLOW_STEP_PARAM_VALUE_MAX_CHARS characters.
        for step in self.steps:
            errors.extend(_param_errors(step))

        # 4d. ``when``: one comparison against a field of an EARLIER step's answer that
        # the step's output_schema declares, types and requires. Earlier only, so a
        # condition can never wait on itself or on a step that runs after it.
        for index, step in enumerate(self.steps):
            errors.extend(_condition_errors(step, self.steps[:index]))

        # 4e. ``next``: targets point down the list, case lists are complete, every step
        # is reachable, and a step reads only answers from steps on every path to it.
        # Only with unique ids, since the checks look steps up by id.
        if len(seen) == len(self.steps):
            errors.extend(_routing_errors(self.steps))

        # 5. Loop guardrail completeness — structural floor (BR-4/FR-8.2).
        for step in self.steps:
            if step.is_loop():
                missing = [
                    name
                    for name, value in (
                        ("max_iterations", step.max_iterations),
                        ("on_stall", step.on_stall),
                        ("on_no_progress", step.on_no_progress),
                    )
                    if value is None
                ]
                if missing:
                    errors.append(
                        f"step '{step.id}': loop must declare all three guards "
                        f"(missing {', '.join(missing)})"
                    )

        if errors:
            raise ValueError("; ".join(errors))
        return self


# ---------------------------------------------------------------------------
# Validation result (returned by validate_only; never raises) — FR-1.3
# ---------------------------------------------------------------------------
class ValidationResult(BaseModel):
    """Structured outcome of ``validate_only``.

    ``pass`` — valid, uses only shipped (executable) constructs.
    ``pass_reserved`` — structurally valid, but uses ≥1 reserved construct;
        ``reserved_notes`` carries honesty-worded "not built yet" notes.
    ``fail`` — structural/name/guard/schema/parse error; ``errors`` has reasons.
    """

    status: Literal["pass", "pass_reserved", "upgrade_required", "fail"]
    reserved_notes: List[str] = Field(default_factory=list)
    errors: List[str] = Field(default_factory=list)
    #: The YAML format the text was written in. ``upgrade_required`` means it is older
    #: than ``WORKFLOW_FORMAT_VERSION`` and its upgraded form validates; the parsed spec
    #: returned with this result is that upgraded form.
    format_version: int = WORKFLOW_FORMAT_VERSION
    #: Keys the upgrade removed because format 1 ignored them: keys this CAO does not
    #: know ("step 'a': whn"), and a step's ``when``, which format 1 never ran. Removing
    #: them does not change how the workflow runs.
    removed_keys: List[str] = Field(default_factory=list)


class LintFinding(BaseModel):
    """One script-lint observation (Bolt 2, U1/C2 — the FR-2.3 findings shape).

    Every finding carries all four fields; ``line`` is a REQUIRED 1-based
    source anchor (FR-2.3 — no finding may omit it).

    ``rule_id`` is a CLOSED set, and it GATES the linter's rule catalogue:
    ``script_lint.py`` cannot emit an id that is not listed here. **Adding a
    lint rule therefore means widening this ``Literal`` in the same change as
    the rule itself** — the prose catalogue in ``script_lint.py``'s module
    docstring describes the rules, but this is what admits them.

    Getting that wrong does not fail gracefully. ``LintFinding(...)`` raises
    ``ValidationError`` for an unlisted id, and it is constructed inside
    ``_walk_tree``, which runs OUTSIDE ``lint_script``'s ``try`` — so the raise
    escapes a function contracted never to raise on input content, as a 500 on
    the validate route (``api/main.py``) and in place of the intended
    ``ScriptLintError`` at the run-path lint gate (``script_runner.py``).

    Do not reuse an existing id to avoid widening: ``workflow_spec_service``
    treats ``rule_id == "syntax"`` as "no parseable AST" and zeroes
    ``spec.inputs``, so borrowing that id silently drops INPUTS extraction.
    """

    rule_id: Literal[
        "syntax",
        "disallowed-import",
        "nondeterminism",
        "dynamic-import",
        # issue #583 — the recovery-policy rules (script_lint.py's catalogue).
        "missing-recovery-policy",
        "unverifiable-recovery-policy",
        "unenforced-recovery-policy",
        # issue #753 — literal script step ids rejected by the run-step route.
        "invalid-step-id",
        # issue #1749 — repeated string-literal step ids across calls in one script.
        "duplicate-step-id",
    ]
    severity: Literal["error", "warning"]
    line: int
    message: str


class TierCollisionError(ValueError):
    """Same-stem name exists in both tiers within one scan dir (U5, FR-4.2).

    A ``ValueError`` subclass — mapped to 409 (a resource conflict, not a
    malformed request) at the API boundary, BEFORE any bare ``ValueError``
    catch, matching the precedent U3 established for
    ``ResumeNotAllowedError``/``ResumeCorruptError``.
    """

    def __init__(self, stem: str) -> None:
        super().__init__(
            f"workflow '{stem}' exists in both the script and YAML tiers "
            "(same-stem collision across tiers)"
        )
        self.stem = stem


class StaleSpecError(ValueError):
    """An update presented a source hash that no longer matches the spec on disk.

    Closes FR-8's second criterion (issue #583, Bolt 3, unit 4): "an update
    presenting a stale source hash is rejected".

    A ``ValueError`` subclass so existing broad handlers still catch it, but a
    DISTINCT type so the API boundary can map it to **409** — a resource conflict,
    not a malformed request — before any bare ``ValueError`` catch, exactly as
    :class:`TierCollisionError` above is mapped.

    The distinction is actionable rather than cosmetic: "your content is wrong"
    (400) and "someone else changed this" (409) demand different responses — fix
    the source, versus re-read and re-apply. A caller that cannot tell them apart
    will retry the same overwrite, which is the behaviour the check exists to
    prevent.

    Carries BOTH hashes so a diagnostician can see which values disagreed.
    """

    def __init__(self, name: str, expected: str, actual: str) -> None:
        super().__init__(
            f"workflow '{name}' has changed on disk since it was read "
            f"(expected source hash {expected}, found {actual}); "
            "re-read the spec and re-apply your changes"
        )
        self.name = name
        self.expected = expected
        self.actual = actual


class ScriptSpec(BaseModel):
    """The ``.py`` counterpart to ``WorkflowSpec`` (U5, E1, C4).

    A pydantic ``BaseModel`` (not a plain dataclass) — every route that
    serializes whatever ``get_workflow`` returns calls ``.model_dump()``
    unconditionally, with no ``isinstance`` branch on the read side
    (BR-7a). TRANSIENT: resolved fresh per ``get_workflow`` call, never
    persisted as a row.
    """

    name: str
    path: str
    source: str
    content_hash: str
    findings: List[LintFinding] = Field(default_factory=list)
    # Typed run-time input declarations extracted from a module-level ``INPUTS``
    # dict literal in the script source (Unit A, FR-A1). AST-parsed at read time,
    # never executed. Absent ``INPUTS`` -> empty dict. Reuses ``InputDecl`` (the
    # same contract the YAML tier carries) so the shared ``_validate_inputs``
    # generalizes across both tiers without a second declaration shape.
    inputs: Dict[str, InputDecl] = Field(default_factory=dict)


class ScriptValidationResult(ValidationResult):
    """The script tier's validate outcome — additive over ``ValidationResult``.

    Subclasses the shipped base (U1-BR-7, Q4=A) so YAML validate output stays
    byte-identical (FR-5.1) and every base-vocabulary consumer renders a
    script result unmodified. ``status`` is INHERITED unnarrowed; a script
    result is never ``pass_reserved`` — enforced by construction in
    ``lint_script`` (only ``pass``/``fail`` are ever emitted), not by
    re-typing the field. ``errors`` carries the Q5=A mirror: one
    ``"line N: [rule_id] message"`` string per ERROR finding; warnings appear
    ONLY in ``findings``.
    """

    tier: Literal["script"] = "script"
    findings: List[LintFinding] = Field(default_factory=list)
    #: A Python workflow has no YAML format, as its ``GET /workflows`` row says (null).
    format_version: Optional[int] = None  # type: ignore[assignment]


class StepResultEnvelope(BaseModel):
    """The durable record of what a step produced — the only thing replay returns (#583, FR-1).

    Written UNCONDITIONALLY at settle (BR-1), which is what makes its absence on a settled
    row FR-4's guard-2 signal. Distinct from ``output_json``, which is legitimately NULL
    whenever a worker returned nothing structured (BR-9) — conflating them would destroy
    guard 2, because "settled with no envelope" would then describe almost every ordinary
    step.

    ``truncated``/``redacted`` self-report (BR-4): FR-12 asks a later agent to reconstruct
    events from persisted evidence alone, and evidence that hides its own lossiness is worse
    than none — a reader cannot otherwise tell a short message from a shortened one.

    ``redacted`` is a BOOLEAN and nothing more (SR-4). The pattern names ``redact_secrets``
    reports are deliberately NOT stored: redaction cascades, so a later pattern can match an
    earlier ``[REDACTED:<name>]`` marker, and a stored name list would look like precise
    evidence of which credential type was present while not being that.

    ``terminal_id`` names a DEAD terminal by replay time and is retained anyway (BR-6): it
    links a replayed result back to the original run's evidence, which FR-12 wants.
    ADR-583-13's ``replayed`` flag on the response is what stops a consumer treating the id
    as live. ``None`` is a legal value (a handoff caller may reuse a terminal).

    Built and read exclusively through ``services/step_result.py``; this model holds no
    logic of its own.
    """

    last_message: str
    status: str
    terminal_id: Optional[str] = None
    truncated: bool = False
    redacted: bool = False
    waited_seconds: Optional[float] = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _default_matches_type(default: Union[str, int, bool], declared: str) -> bool:
    """Return True if ``default`` is consistent with the declared input type.

    Note ``bool`` is checked BEFORE ``int`` because ``bool`` is a subclass of
    ``int`` in Python — otherwise ``True`` would spuriously satisfy ``int``.
    """
    if declared == "bool":
        return isinstance(default, bool)
    if declared == "int":
        return isinstance(default, int) and not isinstance(default, bool)
    # "string" and "path" both carry their value as a string at authoring time.
    return isinstance(default, str)


def _yaml_kind(value: Any) -> str:
    """Name a parsed YAML value's type the way a spec author would write it."""
    if value is None:
        return "null"
    if isinstance(value, str):
        return "a string"
    if isinstance(value, bool):  # before int: bool is an int subclass
        return "a boolean"
    if isinstance(value, (int, float)):
        return "a number"
    if isinstance(value, (list, tuple)):
        return "a list"
    if isinstance(value, dict):
        return "a mapping"
    return type(value).__name__


def _param_errors(step: "WorkflowStep") -> List[str]:
    """Return the grammar errors in one step's ``params``, each naming the step and key.

    ``params`` is a ``SkipValidation`` field, so the raw parsed value arrives here
    unchecked. Every rule is enforced here, which keeps each violation in the one
    aggregated ``ValueError`` (BR-7) instead of a bare Pydantic field error.
    """
    params: Any = step.params
    if params is None:
        return []
    if not isinstance(params, dict):
        return [
            f"step '{step.id}': params must be a mapping of names to string values, "
            f"not {_yaml_kind(params)}"
        ]
    errors: List[str] = []
    if len(params) > WORKFLOW_MAX_STEP_PARAMS:
        errors.append(
            f"step '{step.id}' declares {len(params)} params (max {WORKFLOW_MAX_STEP_PARAMS})"
        )
    for key, value in params.items():
        if not isinstance(key, str) or not _PARAM_KEY_RE.fullmatch(key):
            errors.append(
                f"step '{step.id}': param name {key!r} is invalid "
                f"(must match {WORKFLOW_STEP_PARAM_KEY_RE})"
            )
        elif not isinstance(value, str):
            errors.append(
                f"step '{step.id}': param '{key}' must be a string, not {_yaml_kind(value)} "
                "(quote the value)"
            )
        elif len(value) > WORKFLOW_STEP_PARAM_VALUE_MAX_CHARS:
            errors.append(
                f"step '{step.id}': param '{key}' is {len(value)} characters "
                f"(max {WORKFLOW_STEP_PARAM_VALUE_MAX_CHARS})"
            )
        elif _LINE_BREAK_RE.search(value):
            errors.append(f"step '{step.id}': param '{key}' must be one line (no line breaks)")
        elif _has_placeholder(value):
            errors.append(
                f"step '{step.id}': param '{key}' contains a {{{{...}}}} placeholder. "
                "Param values are fixed when the workflow is built."
            )
    return errors


def _has_placeholder(value: str) -> bool:
    """True when the engine would find a ``{{...}}`` placeholder in ``value``.

    Uses the engine's own pattern (``WORKFLOW_PLACEHOLDER_RE``) on ``value`` with each
    run of whitespace cut to one space. That keeps the answer: a match is ``{{``, a run of
    characters that are not braces, then ``}}``, and cutting whitespace changes neither
    the braces nor whether a run is empty. It also bounds the time. On a long whitespace
    run the pattern's ``\\s*`` and ``[^{}]+?`` can split the run in many ways, and a
    512-character value took about 24 ms to search.
    """
    return _PLACEHOLDER_RE.search(_WHITESPACE_RUN_RE.sub(" ", value)) is not None


def _schema_depth(node: Any, _depth: int = 1, _cap: Optional[int] = None) -> int:
    """Max nesting depth of a JSON-Schema-like dict/list structure.

    Bails as soon as the depth exceeds ``_cap`` (when given) instead of fully
    descending first. A spec nested deeper than Python's recursion limit is
    reachable well within the byte cap, so a full descent would raise
    ``RecursionError`` and escape the non-raising ``validate_only`` contract
    (FR-1.3). Returning ``_cap + 1`` is enough for the caller's ``> cap`` check.
    """
    if _cap is not None and _depth > _cap:
        return _depth
    if isinstance(node, dict):
        if not node:
            return _depth
        return max(_schema_depth(v, _depth + 1, _cap) for v in node.values())
    if isinstance(node, list):
        if not node:
            return _depth
        return max(_schema_depth(v, _depth + 1, _cap) for v in node)
    return _depth


def _check_output_schema(schema: Dict[str, Any]) -> Optional[str]:
    """Validate an ``output_schema`` is well-formed JSON-Schema + within depth.

    Uses the jsonschema library's OWN meta-schema (Draft 2020-12) so the author
    schema and N4's runtime worker-output validation agree (same validator
    family) and the parser-divergence bypass is closed (SD-3.1). Returns an
    error string, or None if the schema is acceptable.
    """
    # Pass the cap so the walk short-circuits instead of fully descending a
    # pathologically nested schema (RecursionError would escape validate_only).
    depth = _schema_depth(schema, _cap=WORKFLOW_OUTPUT_SCHEMA_MAX_DEPTH)
    if depth > WORKFLOW_OUTPUT_SCHEMA_MAX_DEPTH:
        return (
            f"output_schema nesting depth {depth} exceeds max "
            f"{WORKFLOW_OUTPUT_SCHEMA_MAX_DEPTH}"
        )
    try:
        jsonschema.Draft202012Validator.check_schema(schema)
    except jsonschema.exceptions.SchemaError as exc:
        # The library's message can be multi-line; collapse to the first line
        # so the aggregated ValueError stays single-line and stably ordered.
        first_line = str(exc).splitlines()[0] if str(exc) else "invalid JSON-Schema"
        return f"output_schema is not valid JSON-Schema: {first_line}"
    return None


# ---------------------------------------------------------------------------
# ``when``: one comparison against a field of an earlier step's answer
# ---------------------------------------------------------------------------
# ``steps.<id>.output.<field>``, an operator and a value. The id and field use the
# characters the engine's ``{{steps.<id>.output.<field>}}`` placeholder accepts. The
# operators are ``==``, ``!=``, ``>``, ``>=``, ``<``, ``<=``, ``contains`` and
# ``!contains``. A word operator needs a space on each side. The value is a string in
# single or double quotes with no quote of the same kind inside, a whole number of at most
# 18 digits, ``true`` or ``false``. ``>``, ``>=``, ``<`` and ``<=`` take a whole number
# (``_NUMERIC_OPS``). ``contains`` and ``!contains`` take a string and ignore case. One anchored pattern:
# nothing else parses, and the text is never evaluated.
_CONDITION_RE = re.compile(
    r"\s*steps\.(?P<step>[A-Za-z0-9_-]+)\.output\.(?P<field>[A-Za-z0-9_-]+)"
    r"(?:\s*(?P<op>==|!=|>=|<=|>|<)\s*|\s+(?P<word>!?contains)\s+)"
    r"(?P<value>'[^'\n]*'|\"[^\"\n]*\"|-?[0-9]{1,18}|true|false)\s*"
)

#: How the condition grammar reads in a validation message.
CONDITION_FORM = (
    "steps.<id>.output.<field>, then ==, !=, >, >=, <, <=, contains or !contains, then a "
    "value: a quoted string, a whole number, true or false"
)

#: The operators that look for text inside a string answer.
_TEXT_OPS = ("contains", "!contains")

#: The operators that compare a whole-number answer. Each needs an integer field and an
#: integer value, so ``steps.x.output.count > 1`` runs the step when the count is above 1.
_NUMERIC_OPS = (">", ">=", "<", "<=")

#: The JSON-Schema type a condition's field declares, by the Python type of its value.
_CONDITION_TYPES: Dict[type, str] = {str: "string", int: "integer", bool: "boolean"}

#: Each type with its article, for messages.
_TYPE_NOUNS: Dict[str, str] = {
    "string": "a string",
    "integer": "an integer",
    "boolean": "a boolean",
}

ConditionOp = Literal["==", "!=", ">", ">=", "<", "<=", "contains", "!contains"]


@dataclass(frozen=True)
class Condition:
    """A parsed ``when``: one field of an earlier step's answer, compared with a value."""

    step_id: str
    field: str
    op: ConditionOp
    value: Union[str, int, bool]
    #: The value as written, for messages (``true``, ``'pass'``, ``3``).
    literal: str

    @property
    def ref(self) -> str:
        """The field the condition reads, as written: ``steps.<id>.output.<field>``."""
        return f"steps.{self.step_id}.output.{self.field}"

    def holds(self, answer: Any) -> bool:
        """Whether the comparison holds for ``answer``, the field's value in the answer.

        ``==`` and ``!=`` compare exactly, with types never mixed. ``contains`` and
        ``!contains`` look for the text inside a string answer and ignore case, as
        GitHub Actions' ``contains()`` does, because an agent's wording varies.
        """
        if self.op in _TEXT_OPS:
            found = isinstance(answer, str) and str(self.value).casefold() in answer.casefold()
            return found if self.op == "contains" else not found
        if self.op in _NUMERIC_OPS:
            return _numeric_holds(answer, self.value, self.op)
        equal = _typed_equal(answer, self.value)
        return equal if self.op == "==" else not equal


def parse_condition(text: str) -> Optional[Condition]:
    """Parse a ``when`` text, or return None when it is not one supported comparison."""
    match = _CONDITION_RE.fullmatch(text)
    if match is None:
        return None
    literal = match.group("value")
    value: Union[str, int, bool]
    if literal in ("true", "false"):
        value = literal == "true"
    elif literal[0] in "'\"":
        value = literal[1:-1]
    else:
        value = int(literal)
    op = cast(ConditionOp, match.group("op") or match.group("word"))
    return Condition(match.group("step"), match.group("field"), op, value, literal)


def answer_matches_schema(answer: Any, schema: Optional[Dict[str, Any]]) -> bool:
    """Whether a step's answer validates against the step's own ``output_schema``.

    The output route validates an answer against the schema the WORKER sends with it,
    and stores it as valid when the worker sends none. A condition must not trust that,
    so the engine checks the answer against the step's declared schema itself before a
    ``when`` reads it. True when the step declares no schema.
    """
    if schema is None:
        return True
    try:
        jsonschema.validate(answer, schema, cls=jsonschema.Draft202012Validator)
    except (jsonschema.ValidationError, jsonschema.SchemaError):
        return False
    return True


def _numeric_holds(actual: Any, expected: Union[str, int, bool], op: str) -> bool:
    """Whether a whole-number ``actual`` stands in relation ``op`` to ``expected``.

    Validation guarantees ``expected`` is an ``int`` and the field is ``integer``, so a
    completed step's answer is a whole number. ``bool`` is rejected even though it is an
    ``int`` subclass, and a whole-number float such as ``3.0`` compares as the integer it
    is. A non-number answer never holds.
    """
    if isinstance(actual, bool) or not isinstance(expected, int):
        return False
    if isinstance(actual, float) and actual.is_integer():
        actual = int(actual)
    if not isinstance(actual, int):
        return False
    if op == ">":
        return actual > expected
    if op == ">=":
        return actual >= expected
    if op == "<":
        return actual < expected
    return actual <= expected


def _typed_equal(actual: Any, expected: Union[str, int, bool]) -> bool:
    """Equality that never mixes types: ``1`` is not ``true``, and ``"1"`` is not ``1``.

    ``bool`` is a subclass of ``int`` in Python, so it is checked first. A whole-number
    float such as ``3.0`` compares as the integer it is, because JSON-Schema (draft 6
    and later) accepts it as an ``integer`` when the answer is validated.
    """
    if isinstance(expected, bool):
        return isinstance(actual, bool) and actual is expected
    if isinstance(expected, int):
        if isinstance(actual, bool):
            return False
        if isinstance(actual, float) and actual.is_integer():
            actual = int(actual)
        return isinstance(actual, int) and actual == expected
    return isinstance(actual, str) and actual == expected


def _condition_errors(step: "WorkflowStep", earlier: List["WorkflowStep"]) -> List[str]:
    """Grammar errors for ``step.when``, read against the steps before it.

    The named step must be earlier in the list, and its ``output_schema`` must list
    the field under ``properties`` and ``required``, with one type: string, integer
    or boolean. Then a completed step always has the field, with that type, and a
    typo in the id, the field or the value fails here rather than in a run. For ``==``
    and ``!=`` the value must have the field's type and, when the field has an
    ``enum``, be one of its values. ``contains`` and ``!contains`` need a string field
    and a non-empty quoted string, which, when the field has an ``enum``, must appear in
    one of its values. Messages hold no ``"; "``, which ``validate_spec_text`` splits on.
    """
    if step.when is None:
        return []
    return _comparison_errors(f"step '{step.id}'", "when", step.when, earlier, "an earlier step")


def _comparison_errors(
    where: str, what: str, text: str, readable: List["WorkflowStep"], scope: str
) -> List[str]:
    """Grammar errors for one comparison ``text``, labelled ``what`` in messages.

    ``readable`` holds the steps the comparison may name, and ``scope`` says which they
    are ("an earlier step"). ``when`` reads earlier steps. A ``next`` case also reads the
    deciding step itself, since a step usually decides on its own answer.
    """
    condition = parse_condition(text)
    if condition is None:
        return [f"{where}: {what} must be one comparison, {CONDITION_FORM} (got {text!r})"]
    named = next((s for s in readable if s.id == condition.step_id), None)
    if named is None:
        return [f"{where}: {what} names step '{condition.step_id}', which is not {scope}"]
    schema = named.output_schema if isinstance(named.output_schema, dict) else {}
    properties = schema.get("properties")
    if not isinstance(properties, dict) or condition.field not in properties:
        return [
            f"{where}: {what} reads {condition.ref}, but the output_schema of step "
            f"'{named.id}' has no property '{condition.field}'"
        ]
    required = schema.get("required")
    if not isinstance(required, list) or condition.field not in required:
        return [
            f"{where}: {what} reads {condition.ref}, but the output_schema of step "
            f"'{named.id}' does not list '{condition.field}' under required"
        ]
    field = properties[condition.field]
    declared = field.get("type") if isinstance(field, dict) else None
    if declared not in ("string", "integer", "boolean"):
        return [
            f"{where}: {what} reads {condition.ref}, which must declare one type: "
            "string, integer or boolean"
        ]
    allowed = field.get("enum")
    shown = ", ".join(json.dumps(v) for v in allowed) if isinstance(allowed, list) else ""
    if condition.op in _TEXT_OPS:
        if not isinstance(condition.value, str):
            return [f"{where}: {condition.op} needs a quoted string, not {condition.literal}"]
        if declared != "string":
            return [
                f"{where}: {what} uses {condition.op} on {condition.ref}, which is "
                f"{_TYPE_NOUNS[declared]}, not a string"
            ]
        if condition.value == "":
            return [f"{where}: {what} looks for an empty string, which every answer contains"]
        needle = condition.value.casefold()
        if isinstance(allowed, list) and not any(
            isinstance(v, str) and needle in v.casefold() for v in allowed
        ):
            return [
                f"{where}: {what} looks for {condition.literal} in {condition.ref}, but none of "
                f"its enum values ({shown}) contains it"
            ]
        return []
    if condition.op in _NUMERIC_OPS:
        # A whole-number comparison: the field must be an integer and the value a whole
        # number. An enum is not checked, because the value is a threshold, not a member.
        if declared != "integer":
            return [
                f"{where}: {what} uses {condition.op} on {condition.ref}, which is "
                f"{_TYPE_NOUNS[declared]}, not a whole number"
            ]
        if not isinstance(condition.value, int) or isinstance(condition.value, bool):
            return [f"{where}: {condition.op} needs a whole number, not {condition.literal}"]
        return []
    given = _CONDITION_TYPES[type(condition.value)]
    if given != declared:
        return [
            f"{where}: {what} compares {condition.ref}, {_TYPE_NOUNS[declared]}, with "
            f"{condition.literal}, {_TYPE_NOUNS[given]}"
        ]
    if isinstance(allowed, list) and not any(_typed_equal(v, condition.value) for v in allowed):
        return [
            f"{where}: {what} compares {condition.ref} with {condition.literal}, which is not "
            f"one of its enum values ({shown})"
        ]
    return []


# ---------------------------------------------------------------------------
# ``next``: where the run goes after a step
# ---------------------------------------------------------------------------
_STEP_REF_RE = re.compile(r"^steps\.([A-Za-z0-9_-]+)\.output\.([A-Za-z0-9_-]+)$")


def next_targets(step: "WorkflowStep") -> List[Optional[str]]:
    """Every place ``step.next`` can send the run: step ids, and ``None`` for the end."""
    if step.next is None:
        return [None]
    if isinstance(step.next, str):
        return [step.next]
    return [case.target for case in step.next]


def _case_list_errors(
    step: "WorkflowStep", readable: List["WorkflowStep"], skippable: Set[str]
) -> List[str]:
    """Grammar errors for a ``next`` case list: its shape, its comparisons, completeness.

    Every case but the last is a ``when`` with a ``to``. The last is a ``when`` case or
    the ``else``. A list with no ``else`` must cover every allowed value of one field with
    ``==`` cases, so a decision always finds a path: an ``enum`` field, or a boolean.
    A list with no ``else`` also needs an answer to decide on, so it is an error when a
    case reads a step in ``skippable``, or when the deciding step is itself in
    ``skippable`` (its prompt reads such a step). A skipped step has no answer, so every
    case would read as false.
    A step that decides may not also have ``when`` or ``on_failure: continue`` for now:
    each would add a way to reach the decision with no answer to decide on.
    """
    assert isinstance(step.next, list)
    where = f"step '{step.id}'"
    errors: List[str] = []
    if not step.next:
        # No "; " in a grammar message: validate_spec_text splits on it.
        return [
            f"{where}: next is an empty list, so write next: with nothing after it to end the run"
        ]
    if step.when is not None:
        errors.append(f"{where}: a step whose next is a list of cases cannot also have when")
    if step.on_failure == "continue":
        errors.append(
            f"{where}: a step whose next is a list of cases cannot use on_failure: continue"
        )
    last = len(step.next) - 1
    for number, case in enumerate(step.next, start=1):
        label = f"next case {number}"
        if case.when is None and not case.is_else:
            errors.append(f"{where}: {label} needs when and to, or else")
            continue
        if case.is_else:
            if case.to is not None:
                errors.append(f"{where}: {label} is else, so it cannot also have to")
            if number - 1 != last:
                errors.append(f"{where}: else must be the last case of next")
            continue
        if case.else_ is not None:
            errors.append(f"{where}: {label} has both when and else")
        if "to" not in case.model_fields_set:
            errors.append(
                f"{where}: {label} needs to: a step id, or to: with nothing after it "
                "to end the run"
            )
        # A when case reaches here: the else case and a case with neither continued above.
        when = case.when or ""
        errors.extend(
            _comparison_errors(where, label, when, readable, "this step or an earlier step")
        )
    if not errors and not step.next[-1].is_else:
        gap = _uncovered_values(step.next, readable)
        if gap is not None:
            errors.append(f"{where}: next {gap}, so add an else case")
        else:
            blocker = _skippable_read(step, skippable)
            if blocker is not None:
                errors.append(
                    f"{where}: its next needs an else, because step '{blocker}' can be skipped"
                )
    return errors


def _prompt_reads(step: "WorkflowStep") -> List[str]:
    """The step ids whose answers ``step``'s prompt reads, in order."""
    found: List[str] = []
    for match in _PLACEHOLDER_RE.finditer(step.prompt):
        ref = _STEP_REF_RE.match(match.group(1).strip())
        if ref is not None:
            found.append(ref.group(1))
    return list(dict.fromkeys(found))


def _skippable_steps(steps: List["WorkflowStep"]) -> Set[str]:
    """The ids of steps a run can skip while it is on their path.

    A step can be skipped when it has a ``when``, or when its prompt reads the answer of
    a step that can be skipped (the engine skips it as ``upstream_skipped``). A step off
    the path is never reached, so ``not_on_path`` does not count here.
    """
    skippable: Set[str] = set()
    for step in steps:
        if step.when is not None or any(r in skippable for r in _prompt_reads(step)):
            skippable.add(step.id)
    return skippable


def _skippable_read(step: "WorkflowStep", skippable: Set[str]) -> Optional[str]:
    """A skippable step that ``step``'s decision rests on, or None.

    The deciding step itself, through a skippable step its prompt reads, comes first.
    Then each step a case reads.
    """
    if step.id in skippable:
        return next((r for r in _prompt_reads(step) if r in skippable), step.id)
    assert isinstance(step.next, list)
    for case in step.next:
        condition = parse_condition(case.when or "")
        if condition is not None and condition.step_id in skippable:
            return condition.step_id
    return None


def _uncovered_values(cases: List[NextCase], readable: List["WorkflowStep"]) -> Optional[str]:
    """Why ``cases`` with no ``else`` can find no path, or None when they cover every value."""
    conditions = [parse_condition(case.when or "") for case in cases]
    if any(c is None or c.op != "==" for c in conditions):
        return "has cases other than ==, which may all be false"
    refs = {c.ref for c in conditions if c is not None}
    if len(refs) != 1:
        return "has cases on more than one field, which may all be false"
    first = conditions[0]
    assert first is not None
    named = next(s for s in readable if s.id == first.step_id)
    field = (named.output_schema or {}).get("properties", {}).get(first.field, {})
    if field.get("type") == "boolean":
        allowed: List[Any] = [True, False]
    elif isinstance(field.get("enum"), list):
        allowed = list(field["enum"])
    else:
        return f"does not cover every value of {first.ref}, which has no enum"
    missing = [
        v for v in allowed if not any(_typed_equal(v, c.value) for c in conditions if c is not None)
    ]
    if missing:
        shown = ", ".join(json.dumps(v) for v in missing)
        return f"does not cover every value of {first.ref} (missing {shown})"
    return None


def _routing_errors(steps: List["WorkflowStep"]) -> List[str]:
    """Grammar errors for every ``next``, then reachability and what each step may read.

    A target must be a step lower in the list, so the list is always a valid run order,
    the engine keeps one pass over it, and no ``next`` can loop. Every step must be
    reachable from the first. A step may read only the answers of steps on every path to
    it (its dominators): in a prompt, in its ``when``, or in a ``next`` case, which may
    also read the step itself. Otherwise a step after two paths join could read a step
    on the path not taken.
    """
    errors: List[str] = []
    index = {step.id: i for i, step in enumerate(steps)}
    skippable = _skippable_steps(steps)
    for i, step in enumerate(steps):
        if isinstance(step.next, list):
            errors.extend(_case_list_errors(step, steps[: i + 1], skippable))
        for target in next_targets(step):
            if target is None:
                continue
            if target not in index:
                errors.append(f"step '{step.id}': next names step '{target}', which does not exist")
            elif index[target] <= i:
                errors.append(
                    f"step '{step.id}': next names step '{target}', which is not below it "
                    "(next only points down the list)"
                )
    if errors:
        return errors

    preds: Dict[str, List[str]] = {step.id: [] for step in steps}
    for step in steps:
        for target in next_targets(step):
            if target is not None and step.id not in preds[target]:
                preds[target].append(step.id)
    # Declaration order is a topological order, since every edge points down.
    dominators: Dict[str, set[str]] = {}
    for i, step in enumerate(steps):
        reached = [p for p in preds[step.id] if p in dominators]
        if i == 0:
            dominators[step.id] = {step.id}
        elif reached:
            dominators[step.id] = set.intersection(*(dominators[p] for p in reached)) | {step.id}
        else:
            errors.append(f"step '{step.id}' cannot be reached: no next leads to it")
    for step in steps:
        if step.id not in dominators:
            continue
        before = dominators[step.id] - {step.id}
        for read in _steps_read(step):
            if read in index and index[read] < index[step.id] and read not in before:
                errors.append(
                    f"step '{step.id}' reads the answer of step '{read}', which is not on "
                    "every path to it"
                )
    return errors


def _steps_read(step: "WorkflowStep") -> List[str]:
    """The step ids whose answers ``step`` reads in its prompt, ``when`` and cases, in order."""
    found: List[str] = _prompt_reads(step)
    texts = [step.when] if step.when is not None else []
    if isinstance(step.next, list):
        texts.extend(case.when for case in step.next if case.when is not None)
    for text in texts:
        condition = parse_condition(text)
        if condition is not None and condition.step_id != step.id:
            found.append(condition.step_id)
    return list(dict.fromkeys(found))


def _constructs_used(spec: WorkflowSpec) -> List[str]:
    """Collect the construct tokens a spec actually uses (stable order).

    Used by ``validate_only`` to compute reserved notes. Order is deterministic
    (mode first, then per-step fields in declaration order) so reserved_notes
    diffs are stable (RD-3.1). A step's ``call`` emits its own value as the token
    (``assign``, ``send_message``) unless it is ``None`` or ``handoff``, the call
    type the engine runs.
    """
    used: List[str] = []
    if spec.mode != "sequential":
        used.append(spec.mode)
    for step in spec.steps:
        if step.call is not None and step.call != "handoff" and step.call not in used:
            used.append(step.call)
        for token, value in (
            ("until", step.until),
            ("max_iterations", step.max_iterations),
            ("on_stall", step.on_stall),
            ("on_no_progress", step.on_no_progress),
        ):
            if value is not None and token not in used:
                used.append(token)
    return used


def _reserved_note(construct: str) -> str:
    """Honesty-worded reserved note (BR-3) — NEVER implies the construct runs."""
    unit = TIER_REGISTRY.get(construct, "reserved")
    if unit == "reserved":
        return f"construct '{construct}' is reserved (not built yet)"
    return f"construct '{construct}' is reserved (not built yet; implemented by unit {unit})"


# ---------------------------------------------------------------------------
# YAML format versions and the upgrade between them
# ---------------------------------------------------------------------------
#: The top-level keys and step keys of format 1, the format before ``version`` existed,
#: that format 2 keeps. The format 1 to 2 upgrade removes any other key, which format 1
#: silently ignored. Format 1 also knew ``when`` but never ran it (it was reserved), so
#: the upgrade removes it too: kept, it would skip a step that always ran.
_V1_SPEC_KEYS = ("name", "description", "mode", "inputs", "steps")
_V1_STEP_KEYS = (
    "id",
    "provider",
    "agent",
    "prompt",
    "engine",
    "output_schema",
    "until",
    "max_iterations",
    "on_stall",
    "on_no_progress",
    "on_failure",
    "retries",
    "call",
    "params",
)


def format_version(data: Dict[str, Any]) -> int:
    """The YAML format ``data`` is written in. No ``version`` means format 1.

    Raises:
        ValueError: ``version`` is not a whole number, is below 1, is newer than this
            CAO, or is format 1 while a step already uses ``next``.
    """
    if "version" not in data:
        version = 1
    else:
        version = data["version"]
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise ValueError(f"version must be a whole number from 1 to {WORKFLOW_FORMAT_VERSION}")
    if version > WORKFLOW_FORMAT_VERSION:
        raise ValueError(
            f"this workflow uses YAML format {version}, which needs a newer CAO "
            f"(this CAO reads format {WORKFLOW_FORMAT_VERSION})"
        )
    if version == 1:
        steps = data.get("steps")
        if isinstance(steps, list) and any(isinstance(s, dict) and "next" in s for s in steps):
            raise ValueError(
                f"next needs version: {WORKFLOW_FORMAT_VERSION} at the top of the workflow"
            )
    return version


def _v1_to_v2(data: Dict[str, Any], removed: List[str]) -> Dict[str, Any]:
    """Format 1 to 2: add ``version: 2``, and give every step ``next``.

    Each step's ``next`` is the step below it, and the last step's is empty, so the
    workflow runs the same steps in the same order. Keys format 1 ignored are removed and
    listed in ``removed``: keys it did not know, and ``when``, which it knew but never ran.
    A ``when`` written empty (as a format 1 run snapshot holds for every step) is removed
    without a listing, since it never said anything. Anything that is not the expected
    shape is left as it is, for validation to name.
    """
    upgraded: Dict[str, Any] = {"version": 2}
    for key, value in data.items():
        if key == "version":
            continue
        if key not in _V1_SPEC_KEYS:
            # ``str()`` because YAML admits a non-string mapping key (``1: foo``), and
            # ``removed`` feeds ``ValidationResult.removed_keys: List[str]``, which would
            # raise on a raw non-string and break the never-raise contract of validate.
            removed.append(str(key))
            continue
        upgraded[key] = value
    steps = upgraded.get("steps")
    if not isinstance(steps, list):
        return upgraded
    new_steps: List[Any] = []
    for i, step in enumerate(steps):
        if not isinstance(step, dict):
            new_steps.append(step)
            continue
        label = f"step '{step.get('id', i + 1)}'"
        new_step = {}
        for key, value in step.items():
            if key in _V1_STEP_KEYS:
                new_step[key] = value
            elif key == "when" and value is None:
                continue
            else:
                removed.append(f"{label}: {str(key)}")
        below = steps[i + 1] if i + 1 < len(steps) else None
        new_step["next"] = below.get("id") if isinstance(below, dict) else None
        new_steps.append(new_step)
    upgraded["steps"] = new_steps
    return upgraded


#: One step per format: ``UPGRADES[n]`` turns format ``n`` into format ``n + 1``.
UPGRADES = {1: _v1_to_v2}


@dataclass(frozen=True)
class SpecUpgrade:
    """``data`` in the current format, the format it was in, and the keys removed."""

    data: Dict[str, Any]
    from_version: int
    removed_keys: List[str]


def upgrade_spec_data(data: Dict[str, Any]) -> SpecUpgrade:
    """Bring raw spec data to ``WORKFLOW_FORMAT_VERSION``, one format at a time.

    Data already in the current format comes back unchanged. Pure: it never touches a
    file, so the caller decides whether the result is written, shown or only run.

    Raises:
        ValueError: as :func:`format_version`.
    """
    version = format_version(data)
    removed: List[str] = []
    current = data
    for step in range(version, WORKFLOW_FORMAT_VERSION):
        current = UPGRADES[step](current, removed)
    return SpecUpgrade(current, version, removed)


def spec_from_snapshot(snapshot_json: str) -> WorkflowSpec:
    """Rebuild a run's spec from its journal snapshot, upgrading an older format in memory.

    A snapshot is the spec model's JSON at run start. One written before a format change
    is upgraded here and never rewritten, so a run journaled under format 1 still
    resumes, replays and shows on the run page.

    Raises:
        ValueError: the snapshot is not JSON, or does not build a valid spec (Pydantic's
            ``ValidationError`` is a ``ValueError``).
    """
    data = json.loads(snapshot_json)
    if not isinstance(data, dict):
        raise ValueError("spec snapshot is not an object")
    return WorkflowSpec.model_validate(upgrade_spec_data(data).data)


class _SpecDumper(yaml.SafeDumper):
    """Writes an upgraded spec readably: empty values as nothing, long text as a block."""


def _represent_none(dumper: yaml.SafeDumper, _value: None) -> yaml.Node:
    return dumper.represent_scalar("tag:yaml.org,2002:null", "")


def _represent_str(dumper: yaml.SafeDumper, value: str) -> yaml.Node:
    style = "|" if "\n" in value else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_SpecDumper.add_representer(type(None), _represent_none)
_SpecDumper.add_representer(str, _represent_str)


def dump_spec_yaml(data: Dict[str, Any]) -> str:
    """Write spec data as YAML in the key order it has, with ``next:`` left empty to end."""
    return str(
        yaml.dump(
            data,
            Dumper=_SpecDumper,
            sort_keys=False,
            allow_unicode=True,
            default_flow_style=False,
            width=100,
        )
    )


def _key_errors(data: Dict[str, Any]) -> List[str]:
    """Unknown keys and missing ``next``, named by step, before the model is built.

    Pydantic reports these as "Extra inputs are not permitted" and "Field required" with
    no step named, so they are found here first, every one of them, in file order.
    """
    errors: List[str] = []
    spec_keys = set(WorkflowSpec.model_fields)
    step_keys = set(WorkflowStep.model_fields)
    case_keys = {"when", "to", "else"}
    for key in data:
        if key not in spec_keys:
            errors.append(f"unknown key '{key}' at the top of the workflow")
    steps = data.get("steps")
    if not isinstance(steps, list):
        return errors
    for i, step in enumerate(steps):
        if not isinstance(step, dict):
            continue
        where = f"step '{step.get('id', i + 1)}'"
        for key in step:
            if key not in step_keys:
                errors.append(f"{where}: unknown key '{key}'")
        if "next" not in step:
            errors.append(
                f"{where}: next is required (a step id, a list of cases, or next: with "
                "nothing after it to end the run)"
            )
        elif not _next_shape_ok(step["next"]):
            # Pydantic would say only "Input should be a valid string", naming no step.
            errors.append(f"{where}: next must be a step id, a list of cases, or empty")
        elif isinstance(step["next"], list):
            for number, case in enumerate(step["next"], start=1):
                for key in case:
                    if key not in case_keys:
                        errors.append(f"{where}: next case {number} has unknown key '{key}'")
    return errors


def _next_shape_ok(value: Any) -> bool:
    """Whether a raw ``next`` is empty, a step id, or a list of case mappings."""
    if value is None or isinstance(value, str):
        return True
    return isinstance(value, list) and all(isinstance(case, dict) for case in value)


def validate_only(text: str) -> ValidationResult:
    """Validate a workflow spec WITHOUT running it (FR-1.3). NEVER raises.

    The result of :func:`validate_spec_text`, without the parsed spec.
    """
    return validate_spec_text(text)[0]


def validate_spec_text(text: str) -> tuple[ValidationResult, Optional[WorkflowSpec]]:
    """Validate a workflow spec WITHOUT running it, and return the spec it parsed.

    The spec is ``None`` unless grammar passed. ``POST /workflows/validate`` uses it to
    check each step's params against its profile, from the same parse, so the text is
    not read or parsed a second time. NEVER raises.

    Accepts the raw YAML **text** of a spec (NOT a path). The byte-cap is
    enforced BEFORE parsing so an oversized spec fails fast without constructing
    a giant object graph. On any parse/grammar failure returns ``status="fail"``
    with split reasons (BR-7). On success, reserved constructs (per
    TIER_REGISTRY + WORKFLOW_SHIPPED_UNITS) yield ``pass_reserved`` with
    honesty-worded notes; a fully-shipped (sequential-only) spec yields ``pass``.

    This function does NO filesystem access (SD-1.2): it never opens a path, so
    no user-controlled value reaches a file API here. File reading lives behind
    the shared path validator in ``workflow_spec_service`` (``_safe_spec_path``),
    which decodes the bytes and passes the resulting text down to us. Keeping the
    model text-only removes the path-injection sink at the source rather than
    relying on the scanner to recognize a sanitizer across a call boundary.
    """
    # Byte cap on the supplied text. The service enforces the same cap on raw
    # bytes before decoding; this guards direct text callers (e.g. the API
    # validate endpoint and unit tests) and any oversized post-decode content.
    if len(text.encode("utf-8")) > WORKFLOW_MAX_SPEC_BYTES:
        return (
            ValidationResult(
                status="fail",
                errors=[f"spec exceeds byte cap (max {WORKFLOW_MAX_SPEC_BYTES})"],
            ),
            None,
        )

    # Parse YAML, then construct the spec (triggers validate_grammar).
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        logger.debug("validate_only: malformed YAML: %s", exc)
        return ValidationResult(status="fail", errors=[f"malformed YAML: {exc}"]), None

    if not isinstance(data, dict):
        return (
            ValidationResult(status="fail", errors=["spec root must be a mapping (YAML object)"]),
            None,
        )

    # An older format is validated in its upgraded form. It passes as
    # ``upgrade_required``, which lists it and shows it but refuses to run it.
    try:
        upgrade = upgrade_spec_data(data)
    except ValueError as exc:
        return ValidationResult(status="fail", errors=[str(exc)]), None
    data = upgrade.data
    key_errors = _key_errors(data)
    if key_errors:
        return (
            ValidationResult(
                status="fail",
                errors=key_errors,
                format_version=upgrade.from_version,
                removed_keys=upgrade.removed_keys,
            ),
            None,
        )
    version_fields: Dict[str, Any] = {
        "format_version": upgrade.from_version,
        "removed_keys": upgrade.removed_keys,
    }

    try:
        spec = WorkflowSpec(**data)
    except (ValueError, TypeError) as exc:
        # Pydantic ValidationError is a ValueError subclass; our aggregated
        # grammar ValueError lands here too. TypeError is caught because YAML
        # admits non-string mapping keys (e.g. ``123: foo``) and ``**``-unpacking
        # such a dict raises TypeError — which must not escape the never-raise
        # contract (FR-1.3). Split on our "; " join so each structural reason is
        # a separate entry; Pydantic field errors arrive as a single
        # (multi-line) string, kept whole.
        message = _extract_validation_message(exc)
        reasons = [r for r in (part.strip() for part in message.split("; ")) if r]
        logger.debug("validate_only: spec failed grammar: %s", reasons)
        return ValidationResult(status="fail", errors=reasons or [message], **version_fields), None

    reserved = [_reserved_note(c) for c in _constructs_used(spec) if is_reserved(c)]
    if upgrade.from_version < WORKFLOW_FORMAT_VERSION:
        return (
            ValidationResult(
                status="upgrade_required",
                reserved_notes=reserved,
                errors=[
                    f"this workflow uses YAML format {upgrade.from_version}; upgrade it to "
                    f"format {WORKFLOW_FORMAT_VERSION} before running it"
                ],
                **version_fields,
            ),
            spec,
        )
    if reserved:
        return ValidationResult(status="pass_reserved", reserved_notes=reserved), spec
    return ValidationResult(status="pass"), spec


def _extract_validation_message(exc: Exception) -> str:
    """Pull a readable message out of an exception (incl. Pydantic's nested form).

    Our ``validate_grammar`` raises a plain ``ValueError("a; b; c")``; Pydantic
    wraps validator ValueErrors in a ``ValidationError`` whose ``str`` is
    multi-line; a non-string YAML key surfaces as a ``TypeError``. We return the
    joined grammar message when present, else the full string.
    """
    # Pydantic ValidationError exposes .errors(); pull each msg out so our
    # aggregated "a; b; c" survives the wrapping.
    errors_fn = getattr(exc, "errors", None)
    if callable(errors_fn):
        try:
            msgs = []
            for err in errors_fn():
                msg = err.get("msg", "")
                # Pydantic prefixes value errors with "Value error, "
                msgs.append(msg.replace("Value error, ", "", 1))
            if msgs:
                return "; ".join(msgs)
        except Exception:  # noqa: BLE001 — defensive: fall back to str(exc) on any odd shape
            logger.debug("validate_only: could not introspect ValidationError, using str()")
    return str(exc)
