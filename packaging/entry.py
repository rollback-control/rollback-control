"""
Standalone binary entrypoint for Nuitka and PyInstaller builds on Windows (.exe) and Apple macOS.

Build examples (from a clean Python 3.12+ virtualenv after `pip install --no-build-isolation .`):

  # Option A — Nuitka (Native C compilation):
  python -m nuitka --onefile --output-filename=rollback-control ^
    --include-package=rollback_control ^
    --include-package-data=rollback_control.defaults ^
    --include-module=rollback_control.__main__ ^
    --include-distribution-metadata=rollback_control ^
    packaging/entry.py

  # Option B — PyInstaller:
  pyinstaller --onefile --name rollback-control ^
    --copy-metadata rollback_control ^
    --collect-data rollback_control.defaults ^
    --hidden-import rollback_control.__main__ ^
    packaging/entry.py
"""

import sys

from rollback_control.cli import main

if __name__ == "__main__":
    sys.exit(main())
