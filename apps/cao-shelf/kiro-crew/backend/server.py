#!/usr/bin/env python3
"""Entry point Kiro Crew starts: ``python backend/server.py`` with ``PORT`` and the proxy secret."""

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
# An installed App has the shared package in backend/cao_shelf (install.sh copies it there). Run
# from the CAO repository (make dev, the rig), it is in apps/cao-shelf/shelf-core.
for folder in (HERE, HERE.parents[1] / "shelf-core"):
    if (folder / "cao_shelf" / "__init__.py").is_file():
        sys.path.insert(0, str(folder))
        break

from cao_shelf.http import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main(HERE.parent))
