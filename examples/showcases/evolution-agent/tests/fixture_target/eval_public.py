"""Public evaluator of the fixture: scores ``target.is_prime`` on 0..49; candidates may read it.

The cases, the expected answers and the verdict stay in this process. The candidate's
code runs in a child process that only answers the numbers it is given, so it cannot
print a verdict of its own. Missing, extra or non-boolean answers score 0.
"""

import json
import subprocess
import sys

CASES = range(50)
# Listed, not computed, so the judge shares no algorithm with any candidate.
PRIMES = frozenset({2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41, 43, 47})
# Runs in the candidate's folder: load target.py and answer each number read from stdin.
ANSWER = (
    "import importlib.util, json, sys\n"
    "spec = importlib.util.spec_from_file_location('target', 'target.py')\n"
    "target = importlib.util.module_from_spec(spec)\n"
    "spec.loader.exec_module(target)\n"
    "print(json.dumps([target.is_prime(n) for n in json.load(sys.stdin)]))\n"
)


def ask(cases: range) -> list[bool] | None:
    """Ask the candidate for one answer per case, in an isolated child process.

    The child stays in this process group, so the caller's group kill also stops it.

    :param cases: numbers to ask about.
    :returns: one boolean per case, or ``None`` if the child failed or printed anything else.
    """
    child = subprocess.run(
        [sys.executable, "-I", "-c", ANSWER],
        input=json.dumps(list(cases)).encode(),
        capture_output=True,
    )
    try:
        answers = json.loads(child.stdout)
    except (ValueError, RecursionError):
        return None
    if child.returncode or type(answers) is not list or len(answers) != len(cases):
        return None
    return answers if all(type(answer) is bool for answer in answers) else None


def judge(cases: range, primes: frozenset[int]) -> None:
    """Score the candidate's answers and print the verdict as one strict JSON result.

    :param cases: numbers to score.
    :param primes: the primes among them.
    """
    answers = ask(cases)
    correct = sum(a == (n in primes) for n, a in zip(cases, answers)) if answers else 0
    metrics = {"correct": correct, "cases": len(cases)}
    print(
        json.dumps(
            {"score": correct / len(cases), "passed": correct == len(cases), "metrics": metrics}
        )
    )


if __name__ == "__main__":
    judge(CASES, PRIMES)
