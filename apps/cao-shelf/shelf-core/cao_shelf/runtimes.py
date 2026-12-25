"""The table of a host's shelf runtimes, one per data directory, shared by the whole process.

A host can load its own modules more than once in one process: Hermes imports the dashboard API
file under one module name and the plugin package (which serves the same calls as RPC methods)
under another. Each copy would keep its own table and start its own poller on the same data
directory. The ``cao_shelf`` package is imported once, so a table kept here is the one table every
copy reads: one poller and one ledger per data directory.

The host builds the runtime and decides the key; this module only holds the table and its lock,
and the keys of the warnings a host logs once per process (``WARNED``, under the same lock), for the
same reason: every copy of the host's modules sees one set.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Dict, Set

RUNTIMES_LOCK = threading.Lock()
RUNTIMES: Dict[Path, Any] = {}
WARNED: Set[str] = set()
