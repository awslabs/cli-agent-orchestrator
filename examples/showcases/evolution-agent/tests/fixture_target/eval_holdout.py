"""Hidden holdout evaluator of the fixture: scores ``target.is_prime`` on 1000..1099.

It lives outside the candidate repo, so a candidate cannot fit its answers to it.

It loads ``target.py`` from the working folder by path and prints one strict JSON result.
"""

import importlib.util
import json
from pathlib import Path

CASES = range(1000, 1100)


def reference(n: int) -> bool:
    """Tell if ``n`` is prime by trial division.

    :param n: number to check.
    :returns: ``True`` if ``n`` is prime.
    """
    return n > 1 and all(n % d for d in range(2, int(n**0.5) + 1))


def main() -> None:
    """Score the candidate's ``is_prime`` against :func:`reference` and print the result."""
    spec = importlib.util.spec_from_file_location("target", Path.cwd() / "target.py")
    target = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(target)
    correct = sum(target.is_prime(n) == reference(n) for n in CASES)
    score, metrics = correct / len(CASES), {"correct": correct, "cases": len(CASES)}
    print(json.dumps({"score": score, "passed": correct == len(CASES), "metrics": metrics}))


if __name__ == "__main__":
    main()
