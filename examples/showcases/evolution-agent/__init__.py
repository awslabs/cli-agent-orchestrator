"""Public names of the evolution-agent kit: run state, worktrees, integrity, evaluation, search.

The folder name has a hyphen, so it is not importable as a package: put the folder
on ``sys.path`` and import the modules by their plain names, as this file does.
"""

from archive import Candidate, IslandArchive, diff_fingerprint
from controller import ABMCTSController, Selection, StopPolicy
from evaluator import BoundedEvaluator, EvalResult, EvaluationError, GateDecision, HoldoutGate
from integrity import EvaluatorManifest, IntegrityError
from state import SCHEMA_VERSION, BudgetExceeded, BudgetLedger, EvolutionState, StateError
from worktree import WorktreeError, WorktreeManager

__all__ = [
    "SCHEMA_VERSION",
    "ABMCTSController",
    "BoundedEvaluator",
    "BudgetExceeded",
    "BudgetLedger",
    "Candidate",
    "EvalResult",
    "EvaluationError",
    "EvaluatorManifest",
    "EvolutionState",
    "GateDecision",
    "HoldoutGate",
    "IntegrityError",
    "IslandArchive",
    "Selection",
    "StateError",
    "StopPolicy",
    "WorktreeError",
    "WorktreeManager",
    "diff_fingerprint",
]
