"""Puts ``shelf-core/`` (the cao_shelf package) and its tests (``cao_shelf_support``) on ``sys.path``."""

import sys
from pathlib import Path

CORE = Path(__file__).resolve().parents[2] / "shelf-core"
for folder in (str(CORE), str(CORE / "tests")):
    if folder not in sys.path:
        sys.path.insert(0, folder)
