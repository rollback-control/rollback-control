#!/usr/bin/env bash
# Builds a self-contained Linux package (.tar.gz) for external users without Python, using an isolated temporary
# build virtualenv so your developer .venv and IDE remain untouched.
#
# The archive holds one folder with the executable, its `_internal/` runtime folder, `USER_MANUAL.pdf`,
# `LICENSE.txt`, `NOTICE.txt`, `INSTALL_LINUX.txt` and (enterprise) `THIRD_PARTY_LICENSES.txt`.
#
# Must be run on Linux. The package runs on distributions whose glibc is at least as new as the one the build
# Python and the driver wheels need, so release builds use a portable Python (see build-binaries.yml).
#
# Usage examples:
#   bash packaging/build_linux.sh --profile enterprise --app-name rollback-control_v1.0
#   bash packaging/build_linux.sh --profile offline --python /usr/bin/python3.13

set -euo pipefail

PROFILE="offline"
APP_NAME="rollback-control_v1.0"
PYTHON_EXE=""
SKIP_SMOKE_TEST="0"
PDF_PAGE_SIZE="Letter"
PDF_BROWSER=""

usage() {
    cat <<'EOF'
Usage: bash packaging/build_linux.sh [options]

Options:
  --profile <offline|enterprise>   Build profile (default: offline)
  --app-name <name>                Executable & archive base name (default: rollback-control_v1.0)
  --python <path>                  Explicit Python 3.12+ interpreter path
  --skip-smoke-test                Skip the clean-room smoke test
  --pdf-page-size <Letter|A4>      USER_MANUAL.pdf page size (default: Letter)
  --pdf-browser <path>             Explicit Chrome/Edge/Chromium binary for PDF rendering
  -h, --help                       Show this help message
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --profile) PROFILE="${2:-}"; shift 2 ;;
        --app-name) APP_NAME="${2:-}"; shift 2 ;;
        --python) PYTHON_EXE="${2:-}"; shift 2 ;;
        --skip-smoke-test) SKIP_SMOKE_TEST="1"; shift ;;
        --pdf-page-size) PDF_PAGE_SIZE="${2:-}"; shift 2 ;;
        --pdf-browser) PDF_BROWSER="${2:-}"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *)
            echo "Error: Unknown option: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

if [ "$(uname -s)" != "Linux" ]; then
    echo "Error: packaging/build_linux.sh must be run on Linux." >&2
    exit 1
fi
case "$PROFILE" in
    offline|enterprise) ;;
    *) echo "Error: --profile must be 'offline' or 'enterprise' (got '$PROFILE')." >&2; exit 2 ;;
esac
if [ -z "$APP_NAME" ]; then
    echo "Error: --app-name must not be empty." >&2
    exit 2
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DIST_DIR="${REPO_ROOT}/dist"
BUILD_DIR="${REPO_ROOT}/build"
ARCH="$(uname -m)"

if [ -z "$PYTHON_EXE" ]; then
    for candidate in python3.13 python3.12 python3.14 python3; do
        if command -v "$candidate" >/dev/null 2>&1 \
            && "$candidate" -c "import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)"; then
            PYTHON_EXE="$(command -v "$candidate")"
            break
        fi
    done
fi
if [ -z "$PYTHON_EXE" ] || [ ! -x "$PYTHON_EXE" ]; then
    echo "Error: Could not find a Python 3.12+ interpreter. Pass --python /path/to/python3." >&2
    exit 1
fi

PKG_VERSION="$("$PYTHON_EXE" "${REPO_ROOT}/backend.py" --print-version)"
echo "Repository root : ${REPO_ROOT}"
echo "Base Python     : ${PYTHON_EXE} ($("$PYTHON_EXE" --version 2>&1))"
echo "Package version : ${PKG_VERSION}"
echo "Build profile   : ${PROFILE}"

TEMP_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/rollback_control_linux_XXXXXX")"
trap 'rm -rf "$TEMP_ROOT"' EXIT
BUILD_PYTHON="${TEMP_ROOT}/venv/bin/python"

echo "==> Create isolated temporary build venv"
"$PYTHON_EXE" -m venv "${TEMP_ROOT}/venv"
"$BUILD_PYTHON" -m pip install --no-build-isolation --no-deps "$REPO_ROOT"

if [ "$PROFILE" = "enterprise" ]; then
    echo "==> Install optional PostgreSQL & MySQL drivers as prebuilt wheels"
    mapfile -t DB_REQS < <("$BUILD_PYTHON" -c "import pathlib, sys, tomllib; print('\n'.join(tomllib.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))['project']['optional-dependencies']['db']))" "${REPO_ROOT}/pyproject.toml")
    if [ "${#DB_REQS[@]}" -eq 0 ]; then
        echo "Error: Could not resolve [db] driver requirements from pyproject.toml." >&2
        exit 1
    fi
    "$BUILD_PYTHON" -m pip install --only-binary=:all: "${DB_REQS[@]}"
fi
"$BUILD_PYTHON" -m pip install pyinstaller

# Locate installed .dist-info so licenses/{LICENSE,NOTICE} and build_provenance.json are guaranteed inside the frozen bundle
DIST_INFO_DIR="$("$BUILD_PYTHON" -c "import importlib.metadata, pathlib; d = importlib.metadata.distribution('rollback_control'); print(pathlib.Path(str(d._path)).resolve())")"
if [ ! -d "$DIST_INFO_DIR" ]; then
    echo "Error: Could not locate installed rollback_control .dist-info in isolated build venv." >&2
    exit 1
fi

PYINSTALLER_ARGS=(
    -m PyInstaller
    --onedir
    --clean
    --noconfirm
    --name "$APP_NAME"
    --distpath "${TEMP_ROOT}/stage"
    --workpath "${BUILD_DIR}/pyinstaller-linux"
    --specpath "$BUILD_DIR"
    --copy-metadata rollback_control
    --add-data "${DIST_INFO_DIR}:$(basename "$DIST_INFO_DIR")"
    --collect-data rollback_control.defaults
    --hidden-import rollback_control.__main__
)
if [ "$PROFILE" = "enterprise" ]; then
    PYINSTALLER_ARGS+=(
        --hidden-import rollback_control.storage.postgres_engine
        --hidden-import rollback_control.storage.mysql_engine
        --collect-all psycopg
        --collect-all psycopg_binary
        --collect-all psycopg_pool
        --collect-all pymysql
        --collect-all dbutils
        --collect-all cryptography
    )
fi

echo "==> Compile standalone Linux bundle (${APP_NAME} + _internal/)"
mkdir -p "$DIST_DIR" "$BUILD_DIR"
"$BUILD_PYTHON" "${PYINSTALLER_ARGS[@]}" "${REPO_ROOT}/packaging/entry.py"

STAGE_DIR="${TEMP_ROOT}/stage/${APP_NAME}"
if [ ! -x "${STAGE_DIR}/${APP_NAME}" ] || [ ! -d "${STAGE_DIR}/_internal" ]; then
    echo "Error: PyInstaller did not create the expected bundle in ${STAGE_DIR}." >&2
    exit 1
fi

cp "${REPO_ROOT}/LICENSE" "${STAGE_DIR}/LICENSE.txt"
cp "${REPO_ROOT}/NOTICE" "${STAGE_DIR}/NOTICE.txt"
PACKAGE_DOCS=(LICENSE.txt NOTICE.txt USER_MANUAL.pdf INSTALL_LINUX.txt)
# Enterprise builds redistribute third-party database drivers: ship their full license texts (incl. LGPL/GPL).
if [ "$PROFILE" = "enterprise" ]; then
    "$BUILD_PYTHON" "${REPO_ROOT}/packaging/third_party_licenses.py" --output "${STAGE_DIR}/THIRD_PARTY_LICENSES.txt"
    PACKAGE_DOCS+=(THIRD_PARTY_LICENSES.txt)
fi

PDF_ARGS=(
    "${REPO_ROOT}/packaging/render_manual_pdf.py"
    --input "${REPO_ROOT}/docs/USER_MANUAL.md"
    --output "${STAGE_DIR}/USER_MANUAL.pdf"
    --page-size "$PDF_PAGE_SIZE"
)
if [[ "$APP_NAME" =~ (^|[-_])(v[0-9]+(\.[0-9]+)*((a|b|rc)[0-9]+)?)$ ]]; then
    PDF_ARGS+=(--release-label "${BASH_REMATCH[2]}")
fi
if [ -n "$PDF_BROWSER" ]; then
    PDF_ARGS+=(--browser "$PDF_BROWSER")
fi
echo "==> Rendering USER_MANUAL.pdf from docs/USER_MANUAL.md"
"$BUILD_PYTHON" "${PDF_ARGS[@]}"

ARCHIVE_NAME="${APP_NAME}-linux-${ARCH}-${PROFILE}.tar.gz"
cat > "${STAGE_DIR}/INSTALL_LINUX.txt" <<EOF
rollback_control (${PKG_VERSION}) - Linux Installation & First Launch
=====================================================================

Nothing else has to be installed: no Python, no libraries, no database drivers.

1. Extract the archive into a folder you can write to, for example your home folder:
     tar -xzf ${ARCHIVE_NAME} -C ~
2. Open a terminal and start the interactive menu:
     cd ~/${APP_NAME}
     ./${APP_NAME}
   Keep the '_internal' folder beside the executable.
3. To use PostgreSQL or MySQL, choose menu [9] and enter your connection details.
4. Optional command-line checks:
     ./${APP_NAME} doctor
     ./${APP_NAME} validate-config

See USER_MANUAL.pdf in this folder for full details.
EOF

ARCHIVE_PATH="${DIST_DIR}/${ARCHIVE_NAME}"
rm -f "$ARCHIVE_PATH"
echo "==> Creating shareable archive: ${ARCHIVE_PATH}"
tar -C "${TEMP_ROOT}/stage" --owner=0 --group=0 --numeric-owner -czf "$ARCHIVE_PATH" "$APP_NAME"
(cd "$DIST_DIR" && sha256sum "$ARCHIVE_NAME" > SHA256SUMS-linux.txt)

if [ "$SKIP_SMOKE_TEST" != "1" ]; then
    echo "==> Running clean-room smoke test on the extracted archive..."
    SMOKE_DIR="${TEMP_ROOT}/smoke"
    SMOKE_HOME="${TEMP_ROOT}/home"
    mkdir -p "$SMOKE_DIR" "$SMOKE_HOME"
    tar -C "$SMOKE_DIR" -xzf "$ARCHIVE_PATH"
    SMOKE_APP_DIR="${SMOKE_DIR}/${APP_NAME}"
    for doc in "${PACKAGE_DOCS[@]}"; do
        if [ ! -s "${SMOKE_APP_DIR}/${doc}" ]; then
            echo "Error: Linux archive is missing ${doc}." >&2
            exit 1
        fi
    done

    SMOKE_OUT=""
    run_smoke_cmd() {
        echo "  [SMOKE] ${APP_NAME} $*"
        if ! SMOKE_OUT="$(cd "$SMOKE_HOME" && env -i HOME="$SMOKE_HOME" PATH="/nonexistent" LANG="C.UTF-8" "${SMOKE_APP_DIR}/${APP_NAME}" "$@" </dev/null 2>&1)"; then
            echo "$SMOKE_OUT"
            echo "Error: Clean-room Linux smoke test failed: ${APP_NAME} $*" >&2
            exit 1
        fi
    }

    run_smoke_cmd --version
    run_smoke_cmd doctor
    if ! grep -q "Standalone Frozen Executable" <<< "$SMOKE_OUT"; then
        echo "$SMOKE_OUT"
        echo "Error: Expected 'Standalone Frozen Executable' in doctor output." >&2
        exit 1
    fi
    # Enterprise: the frozen app itself must load every bundled PostgreSQL / MySQL driver (incl. libpq).
    if [ "$PROFILE" = "enterprise" ]; then
        if ! grep -Eq '^\[PASS\] Database Drivers: PostgreSQL ready .* \| MySQL ready ' <<< "$SMOKE_OUT"; then
            echo "$SMOKE_OUT"
            echo "Error: Enterprise build cannot load its bundled database drivers." >&2
            exit 1
        fi
        grep "Database Drivers:" <<< "$SMOKE_OUT"
    fi
    run_smoke_cmd validate-config
    for scenario in S01 S02 S14 S24; do
        run_smoke_cmd demo --scenario "$scenario" --mode mock
    done
    run_smoke_cmd run --workflow S05 --mode mock
    run_smoke_cmd verify --suite all

    for expected in runtime.json input output output/acceptance_verification.json; do
        if [ ! -e "${SMOKE_APP_DIR}/${expected}" ]; then
            echo "Error: Clean-room Linux smoke test did not create ${expected} beside the executable." >&2
            exit 1
        fi
    done
    "$PYTHON_EXE" - "${SMOKE_APP_DIR}/output/acceptance_verification.json" <<'PY'
import json, pathlib, sys
acc = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
if acc.get("overall_status") != "PASSED":
    raise SystemExit(f"Acceptance overall_status={acc.get('overall_status')!r}, expected 'PASSED'")
gate6 = next((g for g in acc.get("documentary_gates", []) if g.get("item") == 6), None)
if not gate6 or gate6.get("status") != "PASS":
    raise SystemExit(f"Gate 6 did not PASS inside the Linux package: {gate6!r}")
PY
    echo "  [PASS] Clean-room Linux smoke test passed (all scenarios + acceptance suite + Gate 6 MIT license)."
fi

echo ""
echo "================================================================================"
echo "LINUX BUILD COMPLETE (${PROFILE} / ${ARCH})"
echo "  Shareable archive : ${ARCHIVE_PATH} ($(du -h "$ARCHIVE_PATH" | cut -f1))"
echo "  Checksums         : ${DIST_DIR}/SHA256SUMS-linux.txt"
echo "================================================================================"
