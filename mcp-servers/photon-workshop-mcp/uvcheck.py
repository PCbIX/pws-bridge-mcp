"""Post-slice check with UVtools - thin shim over the shared implementation.

The analysis lives in one place (`resin-shared/resin_uvtools.py`) so the Photon Workshop MCP and
the DragonFruit MCP report the same numbers for the same file. This module keeps the historical
name and API that `server.py` imports.

Set `RESIN_SHARED_DIR` to point at the shared directory; otherwise the sibling layout of this
workspace is used.
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_CANDIDATES = [
    os.environ.get("RESIN_SHARED_DIR", ""),
    os.path.abspath(os.path.join(_HERE, "..", "..", "..", "resin-shared")),
    os.path.abspath(os.path.join(_HERE, "..", "..", "resin-shared")),
]

for _candidate in _CANDIDATES:
    if _candidate and os.path.isfile(os.path.join(_candidate, "resin_uvtools.py")):
        sys.path.insert(0, _candidate)
        break

from resin_uvtools import (  # noqa: E402,F401  (re-exported for server.py)
    check,
    parse_issues,
    properties,
    sha256,
    summarize,
    uvtools_cmd,
    uvtools_version,
)
