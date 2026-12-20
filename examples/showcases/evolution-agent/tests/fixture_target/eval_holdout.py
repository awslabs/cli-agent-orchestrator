"""Hidden holdout evaluator of the fixture: scores ``target.is_prime`` on 1000..1099.

It lives outside the candidate repo, so a candidate cannot read its expected answers. Its
inputs do reach the candidate's code while it is judged, so the caller must give that code no
storage that outlives the run. It judges as ``eval_public.py`` does, loading that file from
its own folder, never the candidate's copy.
"""

import importlib.util
from pathlib import Path

CASES = range(1000, 1100)
# Listed, not computed, so the judge shares no algorithm with any candidate.
PRIMES = frozenset(
    {1009, 1013, 1019, 1021, 1031, 1033, 1039, 1049, 1051, 1061, 1063, 1069, 1087, 1091, 1093, 1097}
)

if __name__ == "__main__":
    spec = importlib.util.spec_from_file_location(
        "judge", Path(__file__).with_name("eval_public.py")
    )
    public = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(public)
    public.judge(CASES, PRIMES)
