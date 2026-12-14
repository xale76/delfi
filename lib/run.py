"""Launcher target: puts the bundled package on sys.path and runs the CLI.

Kept separate from the package so the launcher can pass a file path (which Git
Bash converts to a native Windows path) instead of relying on PYTHONPATH.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from delfi.cli import main  # noqa: E402

sys.exit(main())
