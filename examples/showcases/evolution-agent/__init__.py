"""Public names of the evolution-agent core: run state, worktrees, integrity, evaluation.

The folder name has a hyphen, so it is not importable as a package: put the folder
on ``sys.path`` and import the modules by their plain names, as this file does.
"""

from evaluator import BoundedEvaluator, EvalResult, EvaluationError, GateDecision, HoldoutGate
from integrity import EvaluatorManifest, IntegrityError
from state import SCHEMA_VERSION, BudgetExceeded, BudgetLedger, EvolutionState, StateError
from worktree import WorktreeError, WorktreeManager

__all__ = [
    "SCHEMA_VERSION",
    "BoundedEvaluator",
    "BudgetExceeded",
    "BudgetLedger",
    "EvalResult",
    "EvaluationError",
    "EvaluatorManifest",
    "EvolutionState",
    "GateDecision",
    "HoldoutGate",
    "IntegrityError",
    "StateError",
    "WorktreeError",
    "WorktreeManager",
]
