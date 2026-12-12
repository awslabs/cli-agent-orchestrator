"""Assemble and freeze a script-tier run's execution manifest (issue #583, unit ``manifest-freeze``).

Where pass 2A's three other units become one behaviour: this module derives a repository baseline, assembles
the fields it can actually know, computes the ``plan_id``, and builds the bounded, redacted envelope. It
re-implements none of that — ``execution_manifest`` owns the envelope, ``plan_identifier`` owns the
identifier, ``git_baseline`` owns the baseline.

IT RETURNS A VALUE AND WRITES NOTHING, AND THAT IS THE WHOLE DESIGN. The two script-tier callers already
call ``workflow_journal.insert_run``; they pass this function's result to it, so the manifest and the run row
land in ONE statement.

Bolt 1 paid for this lesson. Its critical hazard was exactly the two-write shape: ``append_step`` +
``update_step`` were two transactions for one logical settle, and a crash between them left a row with a
settled state and a NULL output that the replay guard could not detect — returning a successful replay
carrying no output. ADR-583-4's answer was a single-transaction settle. The equivalent window here would
produce a run row whose ``manifest_json`` is NULL, INDISTINGUISHABLE from a YAML run and from a failed
freeze, so nothing could tell a crashed freeze from a benign absence. Eliminating the interval eliminates the
state.

BEST-EFFORT AND TOTAL: freeze_manifest returns a JSON value or a closed unavailable reason; the
build_manifest_json compatibility wrapper returns None on failure. The approval gate decides admission. This
matches ``_journal_insert_run``'s stated posture ("journal write is best-effort; in-memory floor still serves
live reads") and INV-4 — a journal concern must never reach into a running step. It is safe because the
failure direction is FAIL-CLOSED: a ``None`` becomes a NULL manifest, which the Bolt 2 approval gate reads as
"never approved" and REFUSES. The failure can never let an unapproved run execute; it can only refuse a run
that should have been allowed.

SIX OF FR-8'S NINE MANIFEST FIELDS ARE OMITTED, AND THE OMISSION IS THE HONEST READING. Verified against
``WorkflowRunRequest`` (exactly ``name_or_path``, ``inputs``, ``run_id``) and ``ScriptSpec`` (``name``,
``path``, ``source``, ``content_hash``, ``findings``, ``inputs``): provider, model, profile, permissions,
limits and retry policy have NO run-level source in the script tier. Each is a per-step argument the Python
passes to ``step()`` while executing — the same property that made ``plan_id`` run-level in the first place,
because script-tier steps are DISCOVERED BY EXECUTING THE PYTHON.

They are omitted rather than written as ``null`` because a ``null`` asserts "this field exists and has no
value", while the truth is that the field has no run-level existence here. Six nulls would collapse "not
applicable in this tier", "not captured" and "genuinely absent" into one indistinguishable token, and the
repair a future reader would most plausibly attempt is inventing run-level execution defaults — a concept
this tier does not have.

FR-8'S PASS CRITERION STILL HOLDS, TRANSITIVELY: those six settings are chosen BY THE SOURCE, so changing any
of them means editing the script, which changes ``content_hash``, which changes ``plan_id``. The source hash
covers all six. That argument is not left as prose — ``test_manifest_freeze.py`` changes a step's provider in
the script source and asserts the identifier changes.

WHAT THIS MODULE DOES NOT DO. It does not write (the callers do, in one statement), does not bound or redact
(``execution_manifest.build`` does), does not compute the identifier (``plan_identifier.compute`` does), does
not resolve memory (``memory-resolve-once``, pass 2B, fills the record this leaves empty), and does not touch
the YAML tier at all.
"""

import hashlib
import json
import logging
import os
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional

from cli_agent_orchestrator.services import execution_manifest, plan_identifier, settings_service
from cli_agent_orchestrator.utils.agent_profiles import (
    ProfileEntry,
    profile_set_digest,
    read_profile_set,
)
from cli_agent_orchestrator.utils.git_baseline import (
    derive_baseline,
    normalize_unavailable_reason,
    root_identity,
)


def _plan_profile_set_digest(profiles: Mapping[str, ProfileEntry]) -> str:
    profile_digest = profile_set_digest(profiles)
    settings = settings_service._load_or_raise()
    blocks = {key: settings[key] for key in ("ephemeral", "model_tiers") if settings.get(key)}
    if not blocks:
        return profile_digest
    encoded = json.dumps(blocks, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    digest = hashlib.sha256()
    for component in (b"ephemeral-plan-profile-v1", profile_digest.encode("utf-8"), encoded):
        digest.update(str(len(component)).encode("ascii") + b":" + component)
    return "sha256:" + digest.hexdigest()


logger = logging.getLogger(__name__)

OMITTED_FIELDS_NOTE = (
    "provider, model, profile, permissions, limits and retry_policy are omitted: they have no "
    "run-level source in the script tier (each is a per-step argument to step()). They are covered "
    "transitively by source_hash, because the script's own source chooses them. The profile NAME is "
    "covered that way; the profile's CONTENT is not, and is covered instead by the profile_set digest "
    "folded into plan_id under scheme plan-v2 (issue #827)."
)
"""Recorded IN the envelope, not only in the design documents.

The envelope is what an agent reads when diagnosing a failed run (FR-12's concern). A divergence from FR-8's
field list explained only in a design artifact is a divergence the reader of the DATA will rediscover, and
most likely misread as missing data.
"""


@dataclass(frozen=True)
class FrozenManifest:
    manifest_json: Optional[str]
    unavailable_reason: Optional[str] = None
    profile_set: Optional[Mapping[str, ProfileEntry]] = None
    """The ONE read of the installed profile set the ``plan_id`` in ``manifest_json`` was computed from.

    The start paths hand this to ``launch_guard.capture(profile_set=...)`` so the per-run guard record
    describes the same snapshot the approval was checked against. Before that, the guard re-read the
    store after the gate, and a profile edited in that window was recorded as the approved state and
    accepted by ``launch_guard.check`` for the rest of the run (PR #1000, P3-3). It also removes the
    second full scan of the profile set from the start path. ``None`` when the freeze did not get as
    far as reading the set.
    """

    root_identity: Optional[Mapping[str, Any]] = None
    """The ONE ``st_dev``/``st_ino`` read of the working-directory root this freeze took. EITHER KIND.

    The same seam as ``profile_set`` above, for the same reason: the start paths hand this to
    ``launch_guard.capture(root_identity=...)`` so the per-run guard compares against the pair this
    freeze read, not a second stat taken after the approval gate — a root replaced in that window would
    otherwise be recorded as the approved one.

    A GIT ROOT IS CARRIED HERE TOO, AND THAT IS NOT THE SAME AS BINDING IT INTO ``plan_id``. The two
    consumers of this one stat want different things, and the asymmetry lives in exactly one of them:

    * ``plan_id`` (through ``derive_baseline``, which folds the pair into the baseline for a NON-GIT
      root only) must not bind a Git root's inode, because a Git root's identity is its commit plus
      worktree digest — content, not location — and binding the inode would destroy "two checkouts in
      the same state are ONE plan". See ``git_baseline``'s module docstring.
    * the LAUNCH GUARD must bind both kinds, because the argument that protects a Git root holds across
      runs only. Nothing recomputes ``plan_id`` inside a run or at resume: resume compares the stored
      value and an agent launch compares only the guard record. So a Git worktree removed and re-added
      at the same path, or a repository re-cloned there, mid-run left every later terminal starting by
      path inside the replacement checkout under the original approval, and nothing refused it
      (fanhongy's ask 2 on PR #1051). The guard's pair never reaches ``plan_id``, so Git identifiers do
      not move.

    ``None`` only when the freeze produced no available baseline or failed outright, in which case the
    run is refused and there is nothing to guard. An unbindable root (no usable inode, unreadable) is
    carried as ``{"bound": False, "reason": ...}`` rather than ``None``, which the guard records and
    skips comparing — there is no pair to compare against.
    """


def freeze_manifest(
    *,
    source_hash: str,
    inputs: Any,
    cwd: Optional[str] = None,
) -> FrozenManifest:
    """Freeze the manifest and retain a closed, path-free reason when identity is unavailable.

    Called ONCE per run, at run-row creation, before any step executes — ``plan_id`` must exist before
    execution for an approval to be checked against it, so a manifest assembled later could only describe
    what already ran.

    TOTAL: raises nothing. Any failure logs a ``warning`` and returns ``None``, which the caller passes to
    ``insert_run`` as a NULL manifest. Only the closed reason is logged; no exception text or field value, because ``inputs``
    is exactly where a credential appears in practice.
    """
    try:
        root = cwd or os.getcwd()
        # issue #827 criterion 2: ONE stat of the root, taken here and threaded through both
        # consumers. ``derive_baseline`` folds it into the non-Git baseline (and therefore into
        # ``plan_id``), and the same value is handed to ``launch_guard.capture`` below the gate, so the
        # identifier and the guard describe the same directory rather than two stats either side of the
        # approval check.
        identity = root_identity(root)
        baseline: Dict[str, Any] = derive_baseline(root, identity=identity)
        if not baseline.get("available"):
            reason = normalize_unavailable_reason(baseline.get("reason"))
            logger.warning("manifest freeze unavailable repository baseline: reason=%s", reason)
            return FrozenManifest(None, reason)
        bound_identity = baseline.get("root_identity")
        if isinstance(bound_identity, dict) and not bound_identity.get("bound"):
            # The fallback is to today's path-only identity, and it is REPORTED rather than silent:
            # the unbound marker is in the baseline, so it is in ``plan_id`` and in the manifest an
            # operator reads. Only the closed reason is logged, never the path.
            logger.warning(
                "manifest freeze could not bind the working-directory root identity: reason=%s",
                bound_identity.get("reason"),
            )

        # issue #827: the ONE thing neither the source hash nor the repository baseline can cover. A
        # step's behaviour and tool policy come from its agent profile's CONTENT, resolved from a file
        # outside the script at launch time, so the transitive-coverage argument below does not reach
        # it: rewriting a profile changed no byte of the script and therefore no byte of the plan_id.
        #
        # An entry the launch path REFUSES (a symlink escaping the store, a ``..`` name, a directory
        # without ``agent.md``) is digested as a sentinel, not raised: it is a classification the reader
        # itself made, and a persistent stray entry must not refuse every script run. An entry that
        # cannot be READ (``PermissionError`` and kin) is a different thing — CAO cannot know what the
        # set is — and fails closed under its own closed reason so the operator is told to look at the
        # profile store rather than to retry a CAO-side failure (PR #1000, P2-1).
        try:
            profile_snapshot = read_profile_set()
        except OSError:
            logger.warning("manifest freeze unavailable profile set: reason=profiles_unreadable")
            return FrozenManifest(None, "profiles_unreadable")
        profile_set = _plan_profile_set_digest(profile_snapshot)

        # Six of FR-8's nine fields are None here because they have no run-level source in this tier
        # (see the module docstring). ``plan_identifier`` renders a None scalar as a distinct
        # not-supplied sentinel, so their absence is part of the identity rather than invisible to it.
        fields = plan_identifier.PlanFields(
            source_hash=source_hash,
            inputs=inputs,
            repo_baseline=baseline,
            provider=None,
            model=None,
            profile=None,
            permissions=None,
            limits=None,
            retry_policy=None,
            profile_set=profile_set,
        )
        plan_id = plan_identifier.compute(fields)

        # ``build`` is the ONLY door: it owns bounding and redaction, so nothing here constructs JSON,
        # truncates, or calls a redactor. Two paths producing manifests would let the newer one skip
        # NFR-1's guarantees entirely.
        envelope = execution_manifest.build(
            plan_id=plan_id,
            source_hash=source_hash,
            inputs=inputs,
            repo_baseline=baseline,
            # The six are left None, which ``_document`` DROPS rather than serialising as null — the
            # distinction between "no run-level existence in this tier" and "exists but empty".
            provider=None,
            model=None,
            profile=None,
            permissions=None,
            limits=None,
            retry_policy=None,
            # The explanation travels IN the envelope, in its own field rather than smuggled into a
            # field meant for a provider name.
            notes=OMITTED_FIELDS_NOTE,
            # Empty at freeze time: there is no resolved memory at run start. ``memory-resolve-once``
            # (pass 2B) owns populating this, and a reader expecting FR-9's payload here would otherwise
            # read the empty record as a defect.
            memory_content="",
            memory_source="",
        )
        return FrozenManifest(
            execution_manifest.serialise(envelope),
            profile_set=profile_snapshot,
            # ``identity`` ITSELF, not ``baseline.get("root_identity")``. The baseline carries the pair
            # for a non-Git root only, deliberately (it is what reaches ``plan_id``), and reading the
            # guard's value back off it made the guard inherit that asymmetry: a Git root arrived as
            # ``None`` and ``_check_root_identity`` skipped it, so a Git worktree swapped mid-run or
            # across a resume was never detected (fanhongy's ask 2 on PR #1051). This is still the ONE
            # stat taken above, so the identifier and the guard describe the same directory and the
            # P3-3 window between them stays closed.
            root_identity=identity,
        )
    except Exception:  # noqa: BLE001 - freeze failure refuses admission, never exposes inputs
        logger.warning("manifest freeze failed: reason=internal")
        return FrozenManifest(None, "internal")


def build_manifest_json(
    *, source_hash: str, inputs: Any, cwd: Optional[str] = None
) -> Optional[str]:
    """Compatibility wrapper for callers that only need the frozen JSON value."""
    return freeze_manifest(source_hash=source_hash, inputs=inputs, cwd=cwd).manifest_json
