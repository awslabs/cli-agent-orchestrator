"""Bounded evaluator subprocesses and a hidden-holdout acceptance gate."""

import json
import math
import os
import resource
import signal
import statistics
import subprocess
import sys
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path

# The evaluator runs candidate code, which must not reach model-provider or code-host keys.
CREDENTIAL_PREFIXES = (
    "ANTHROPIC_",
    "OPENAI_",
    "AZURE_",
    "AWS_",
    "GEMINI_",
    "GOOGLE_",
    "MISTRAL_",
    "COPILOT_",
)
CREDENTIAL_NAMES = frozenset({"GITHUB_TOKEN", "GH_TOKEN", "SIFT_JUDGE_KEY"})


class EvaluationError(RuntimeError):
    """The evaluator timed out, exited non-zero, or printed a result outside the contract."""


@dataclass(frozen=True)
class EvalResult:
    """One evaluator verdict.

    :param score: finite score; higher is better.
    :param passed: whether every check of the evaluator passed.
    :param metrics: free-form metrics from the evaluator.
    """

    score: float
    passed: bool
    metrics: dict


def _finite(token: str) -> float:
    """Parse a JSON number or constant token, refusing ``NaN`` and infinities.

    :param token: text of the token.
    :returns: the finite float.
    :raises ValueError: if the value is not finite.
    """
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"non-finite number {token}")
    return value


def parse_result(stdout: bytes) -> EvalResult:
    """Parse evaluator stdout as exactly one strict JSON result in UTF-8.

    :param stdout: whole stdout: one object with the keys score, passed and metrics.
    :returns: the result.
    :raises EvaluationError: on bytes that are not UTF-8, malformed or too deeply nested
        JSON, a non-finite number, missing or extra keys, a score that is not a number,
        a non-bool ``passed`` or non-object metrics.
    """
    try:
        data = json.loads(stdout.decode("utf-8"), parse_float=_finite, parse_constant=_finite)
    except (ValueError, RecursionError) as exc:  # UnicodeDecodeError is a ValueError
        raise EvaluationError(f"evaluator output is not strict JSON: {exc}") from None
    if type(data) is not dict or data.keys() != {"score", "passed", "metrics"}:
        raise EvaluationError("evaluator result needs exactly the keys score, passed and metrics")
    score, passed, metrics = data["score"], data["passed"], data["metrics"]
    if type(score) not in (int, float) or abs(score) > sys.float_info.max:
        raise EvaluationError(f"score {score!r} is not a finite number")
    if type(passed) is not bool or type(metrics) is not dict:
        raise EvaluationError("passed must be a bool and metrics an object")
    return EvalResult(float(score), passed, metrics)


@dataclass(frozen=True)
class BoundedEvaluator:
    """Run one evaluator command in its own session, bounded in time and optionally memory.

    :param command: argv of the evaluator; it prints one strict JSON result.
    :param timeout_s: wall-clock limit of one run.
    :param memory_bytes: ``RLIMIT_AS`` of the evaluator and its children, or ``None``;
        Linux enforces it, macOS may not.
    """

    command: Sequence[str]
    timeout_s: float
    memory_bytes: int | None = None

    def run(self, cwd: Path) -> EvalResult:
        """Run the evaluator once in ``cwd``, without provider credentials.

        :param cwd: folder to run in, such as a candidate worktree.
        :returns: the parsed result.
        :raises EvaluationError: on timeout, a non-zero exit, or a result outside the contract.
        """
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in CREDENTIAL_NAMES and not k.startswith(CREDENTIAL_PREFIXES)
        }
        limit = None
        if self.memory_bytes is not None:
            limit = partial(resource.setrlimit, resource.RLIMIT_AS, (self.memory_bytes,) * 2)
        with subprocess.Popen(
            list(self.command),
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            preexec_fn=limit,
        ) as proc:
            try:
                stdout, stderr = proc.communicate(timeout=self.timeout_s)
            except subprocess.TimeoutExpired:
                raise EvaluationError(f"evaluator timed out after {self.timeout_s} s") from None
            finally:
                # Kill the whole group, also after a clean exit, so no grandchild outlives
                # the run. The group is gone (ProcessLookupError) if nothing is left in it.
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
        if proc.returncode:
            tail = stderr[-2000:].decode(errors="replace")
            raise EvaluationError(f"evaluator exited {proc.returncode}: {tail}")
        return parse_result(stdout)


@dataclass(frozen=True)
class GateDecision:
    """Outcome of one holdout comparison.

    :param accepted: whether every candidate run passed and the candidate beat the
        baseline by more than the noise margin.
    :param baseline_mean: mean holdout score of the baseline.
    :param candidate_mean: mean holdout score of the candidate.
    :param noise_margin: the larger score range of the two sides' repeats.
    """

    accepted: bool
    baseline_mean: float
    candidate_mean: float
    noise_margin: float


@dataclass(frozen=True)
class HoldoutGate:
    """Accept a candidate only for a gain on a hidden holdout that is larger than noise.

    :param evaluator: runs the hidden holdout command, which candidates never see.
    :param repeats: runs per side; at least 2, so that noise is measured.
    :raises ValueError: if ``repeats`` is below 2.
    """

    evaluator: BoundedEvaluator
    repeats: int = 3

    def __post_init__(self) -> None:
        """Refuse fewer than two repeats, because one run cannot measure noise."""
        if self.repeats < 2:
            raise ValueError(f"repeats must be >= 2 to measure noise, not {self.repeats}")

    def compare(self, baseline: Path, candidate: Path) -> GateDecision:
        """Run the holdout ``repeats`` times on each tree and decide.

        The margin is the larger score range of the two sides, so one lucky run of a
        noisy candidate cannot win.

        :param baseline: tree of the current best program.
        :param candidate: candidate worktree.
        :returns: the decision; accepted only if every candidate run passed and the
            candidate mean is above the baseline mean plus the noise margin.
        :raises EvaluationError: if a holdout run fails.
        """
        base = [self.evaluator.run(baseline).score for _ in range(self.repeats)]
        runs = [self.evaluator.run(candidate) for _ in range(self.repeats)]
        cand = [run.score for run in runs]
        margin = max(max(base) - min(base), max(cand) - min(cand))
        base_mean, cand_mean = statistics.fmean(base), statistics.fmean(cand)
        accepted = all(run.passed for run in runs) and cand_mean > base_mean + margin
        return GateDecision(accepted, base_mean, cand_mean, margin)
