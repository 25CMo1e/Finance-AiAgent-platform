#!/usr/bin/env python3
"""Launcher for the local web GUI: ``python gui.py [--port 8765] [--no-browser]``.

Equivalent to ``python agent.py --gui``.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from comps_agent.gui import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
