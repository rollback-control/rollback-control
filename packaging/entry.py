"""
Standalone binary entrypoint for Nuitka and PyInstaller builds on Windows (.exe), Apple macOS and Linux.

Recommended one-command builds & clean-room verification (each uses an isolated temp venv,
leaving your developer `.venv` and IDE untouched):
  - Windows (.exe + shareable .zip with USER_MANUAL.pdf, LICENSE.txt, NOTICE.txt;
    enterprise also THIRD_PARTY_LICENSES.txt):
      .\\packaging\\build_windows_exe.ps1 -Profile offline -ExeName rollback-control_v1.0
      .\\packaging\\build_windows_exe.ps1 -Profile enterprise -ExeName rollback-control_v1.0
  - Apple macOS (.app + compressed .dmg + shareable .zip with USER_MANUAL.pdf, LICENSE.txt, NOTICE.txt;
    enterprise also THIRD_PARTY_LICENSES.txt; run on an Apple MacBook):
      bash packaging/build_macos_dmg.sh --profile offline --app-name rollback-control_v1.0
      bash packaging/build_macos_dmg.sh --profile enterprise --app-name rollback-control_v1.0
  - Linux (executable + shareable .tar.gz with the same documents; run on Linux):
      bash packaging/build_linux.sh --profile enterprise --app-name rollback-control_v1.0
  - Automated cross-platform CI (builds Windows .exe/.zip, macOS .dmg/.zip & Linux .tar.gz without a local Mac):
      Trigger `.github/workflows/build-binaries.yml` via GitHub Actions (`workflow_dispatch` or `v*` tag).

Manual build examples (from a clean non-editable Python 3.12+ build virtualenv):
  - Lightweight offline-only binary (SQLite :memory: / local file):
      pip install --no-build-isolation .
      # PyInstaller:
      pyinstaller --onefile --name rollback-control_v1.0 --specpath build ^
        --copy-metadata rollback_control ^
        --collect-data rollback_control.defaults ^
        --hidden-import rollback_control.__main__ ^
        packaging/entry.py
      # Nuitka:
      python -m nuitka --onefile --output-filename=rollback-control_v1.0 ^
        --include-package=rollback_control ^
        --include-package-data=rollback_control.defaults ^
        --include-module=rollback_control.__main__ ^
        --include-distribution-metadata=rollback_control ^
        packaging/entry.py

  - Enterprise binary with built-in PostgreSQL & MySQL adapters (Windows x64 & macOS Intel/Apple Silicon):
      pip install --no-build-isolation --no-deps .
      pip install --only-binary=:all: "psycopg[binary,pool]>=3.2.0" "pymysql>=1.1.0" "cryptography>=42.0.0" "dbutils>=3.1.0"
      # PyInstaller (includes dynamic importlib DB drivers):
      pyinstaller --onefile --name rollback-control_v1.0 --specpath build ^
        --copy-metadata rollback_control ^
        --collect-data rollback_control.defaults ^
        --hidden-import rollback_control.__main__ ^
        --hidden-import rollback_control.storage.postgres_engine ^
        --hidden-import rollback_control.storage.mysql_engine ^
        --collect-all psycopg ^
        --collect-all psycopg_binary ^
        --collect-all psycopg_pool ^
        --collect-all pymysql ^
        --collect-all dbutils ^
        --collect-all cryptography ^
        packaging/entry.py
      # Nuitka:
      python -m nuitka --onefile --output-filename=rollback-control_v1.0 ^
        --include-package=rollback_control ^
        --include-package-data=rollback_control.defaults ^
        --include-module=rollback_control.__main__ ^
        --include-distribution-metadata=rollback_control ^
        --include-package=psycopg ^
        --include-package=psycopg_binary ^
        --include-package=psycopg_pool ^
        --include-package=pymysql ^
        --include-package=dbutils ^
        --include-package=cryptography ^
        packaging/entry.py

License & Redistribution Notes:
  - Always include `LICENSE` and `NOTICE` alongside distributed standalone binaries
    (required by the MIT License; `--include-distribution-metadata` / `--copy-metadata`
    and dist-info `licenses/` bundling also embed `dist-info/licenses/{LICENSE,NOTICE}`
    inside the frozen bundle so Gate 6 passes offline).
  - Enterprise `.[db]` binaries that bundle optional third-party drivers incorporate
    `psycopg`/`psycopg_binary` (LGPL-3.0; `libpq` under PostgreSQL License),
    `cryptography` (Apache-2.0 OR BSD-3-Clause), `PyMySQL` (MIT), and `DBUtils` (MIT).
    All build scripts generate THIRD_PARTY_LICENSES.txt for enterprise packages with
    `packaging/third_party_licenses.py` (full license texts, including GNU LGPL v3 + GPL v3
    for psycopg, the PostgreSQL License for libpq and Apache-2.0 for OpenSSL, plus where to
    obtain the source and how to replace the drivers) and fail if any text is missing.
    Keep that file alongside every redistributed enterprise package.
"""

import sys

from rollback_control.cli import main

if __name__ == "__main__":
    sys.exit(main())
