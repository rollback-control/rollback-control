"""
Standalone binary entrypoint for Nuitka and PyInstaller builds on Windows (.exe) and Apple macOS.

Build examples (from a clean Python 3.12+ virtualenv):
  - Lightweight offline-only binary (SQLite :memory: / local file):
      pip install --no-build-isolation .
  - Enterprise binary with built-in PostgreSQL & MySQL adapters (Windows x64 & macOS Intel/Apple Silicon):
      pip install --no-build-isolation ".[db]"

  # Option A — Nuitka (Native C compilation):
  python -m nuitka --onefile --output-filename=rollback-control ^
    --include-package=rollback_control ^
    --include-package-data=rollback_control.defaults ^
    --include-module=rollback_control.__main__ ^
    --include-distribution-metadata=rollback_control ^
    --include-package=psycopg_binary ^
    packaging/entry.py

  # Option B — PyInstaller:
  pyinstaller --onefile --name rollback-control ^
    --copy-metadata rollback_control ^
    --collect-data rollback_control.defaults ^
    --collect-binaries psycopg_binary ^
    --hidden-import rollback_control.__main__ ^
    --hidden-import rollback_control.storage.postgres_engine ^
    --hidden-import rollback_control.storage.mysql_engine ^
    packaging/entry.py

License & Redistribution Notes:
  - Always include `LICENSE` and `NOTICE` alongside distributed standalone binaries
    (required by the MIT License; `--include-distribution-metadata` / `--copy-metadata`
    also embeds `dist-info/licenses/{LICENSE,NOTICE}` inside the frozen bundle).
  - Enterprise `.[db]` binaries that bundle optional third-party drivers incorporate
    `psycopg`/`psycopg_binary` (LGPL-3.0; `libpq` under PostgreSQL License),
    `cryptography` (Apache-2.0 OR BSD-3-Clause), `PyMySQL` (MIT), and `DBUtils` (MIT).
    Preserve third-party notices and review LGPL-3.0 obligations when redistributing
    one-file binaries containing `psycopg`.
"""

import sys

from rollback_control.cli import main

if __name__ == "__main__":
    sys.exit(main())
