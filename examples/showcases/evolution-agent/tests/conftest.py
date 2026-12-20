"""Put the kit folder on ``sys.path``: its modules are plain files, not an installed package."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
