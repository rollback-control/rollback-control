#!/usr/bin/env bash
# Builds a self-contained Apple macOS application bundle (.app), compressed disk
# image (.dmg), and shareable macOS archive (.zip via ditto) for external users
# without Python, using an isolated temporary build virtualenv in /tmp so your
# developer .venv and IDE remain untouched.
#
# Both the .dmg and .zip bundle `<APP_NAME>.app`, `USER_MANUAL.pdf`, `LICENSE.txt`,
# `NOTICE.txt`, and `INSTALL_MACOS.txt`.
#
# Must be run on macOS (Apple Silicon arm64 or Intel x86_64; local MacBook or macOS CI).
#
# Usage examples:
#   ./packaging/build_macos_dmg.sh
#   ./packaging/build_macos_dmg.sh --profile offline --app-name rollback-control_v1.0
#   ./packaging/build_macos_dmg.sh --profile offline --app-name rollback-control_v1.0 --reuse-build-venv --skip-install-deps
#   ./packaging/build_macos_dmg.sh --profile enterprise --app-name rollback-control_v1.0
#   ./packaging/build_macos_dmg.sh --codesign-identity "Developer ID Application: Your Org (TEAMID)"

set -euo pipefail

PROFILE="offline"
APP_NAME="rollback-control_v1.0"
PYTHON_EXE=""
BUILD_VENV_DIR=""
TARGET_ARCH="native"
REUSE_BUILD_VENV="0"
SKIP_INSTALL_DEPS="0"
SKIP_SMOKE_TEST="0"
KEEP_BUILD_VENV="0"
CODESIGN_IDENTITY="-"
PDF_PAGE_SIZE="Letter"
PDF_BROWSER=""

usage() {
    cat <<'EOF'
Usage: ./packaging/build_macos_dmg.sh [options]

Options:
  --profile <offline|enterprise>   Build profile (default: offline)
  --app-name <name>                App, DMG & ZIP base name (default: rollback-control_v1.0)
  --python <path>                  Explicit Python 3.12+ interpreter path
  --build-venv <dir>               Temporary build venv path (default: /tmp/rollback_control_build_venv_<profile>)
  --target-arch <arch>             native | arm64 | x86_64 | universal2 (default: native)
  --reuse-build-venv               Reuse existing temp build venv for faster rebuilds
  --skip-install-deps              Skip PyInstaller/driver pip install (still refreshes rollback_control)
  --skip-smoke-test                Skip clean-room DMG & ZIP smoke tests
  --keep-build-venv                Keep temp build venv after build finishes
  --codesign-identity <identity>   codesign identity (default: "-" ad-hoc signing)
  --pdf-page-size <Letter|A4>      USER_MANUAL.pdf page size (default: Letter)
  --pdf-browser <path>             Explicit Chrome/Edge/Chromium binary for PDF rendering
  -h, --help                       Show this help message
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --profile)
            PROFILE="${2:-}"
            shift 2
            ;;
        --app-name)
            APP_NAME="${2:-}"
            shift 2
            ;;
        --python)
            PYTHON_EXE="${2:-}"
            shift 2
            ;;
        --build-venv)
            BUILD_VENV_DIR="${2:-}"
            shift 2
            ;;
        --target-arch)
            TARGET_ARCH="${2:-}"
            shift 2
            ;;
        --reuse-build-venv)
            REUSE_BUILD_VENV="1"
            shift
            ;;
        --skip-install-deps)
            SKIP_INSTALL_DEPS="1"
            shift
            ;;
        --skip-smoke-test)
            SKIP_SMOKE_TEST="1"
            shift
            ;;
        --keep-build-venv)
            KEEP_BUILD_VENV="1"
            shift
            ;;
        --codesign-identity)
            CODESIGN_IDENTITY="${2:-}"
            shift 2
            ;;
        --pdf-page-size)
            PDF_PAGE_SIZE="${2:-}"
            shift 2
            ;;
        --pdf-browser)
            PDF_BROWSER="${2:-}"
            shift 2
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "Error: Unknown option: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

if [ "$(uname -s)" != "Darwin" ]; then
    echo "Error: packaging/build_macos_dmg.sh must be run on macOS (Darwin)." >&2
    echo "Hint : Run this script on an Apple MacBook or trigger .github/workflows/build-binaries.yml on GitHub Actions." >&2
    exit 1
fi

case "$PROFILE" in
    offline|enterprise) ;;
    *)
        echo "Error: --profile must be 'offline' or 'enterprise' (got '$PROFILE')." >&2
        exit 2
        ;;
esac

case "$TARGET_ARCH" in
    native|arm64|x86_64|universal2) ;;
    *)
        echo "Error: --target-arch must be native, arm64, x86_64, or universal2 (got '$TARGET_ARCH')." >&2
        exit 2
        ;;
esac

case "$PDF_PAGE_SIZE" in
    Letter|A4) ;;
    *)
        echo "Error: --pdf-page-size must be 'Letter' or 'A4' (got '$PDF_PAGE_SIZE')." >&2
        exit 2
        ;;
esac

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
DIST_DIR="${REPO_ROOT}/dist"
BUILD_DIR="${REPO_ROOT}/build"
PYINSTALLER_WORK_DIR="${BUILD_DIR}/pyinstaller-macos"
PYINSTALLER_DIST_DIR="${BUILD_DIR}/pyinstaller-macos-dist"
ENTRY_SCRIPT="${REPO_ROOT}/packaging/entry.py"

HOST_ARCH="$(uname -m)"
if [ "$TARGET_ARCH" = "native" ]; then
    EFFECTIVE_ARCH="$HOST_ARCH"
else
    EFFECTIVE_ARCH="$TARGET_ARCH"
fi

resolve_base_python() {
    if [ -n "$PYTHON_EXE" ]; then
        if [ ! -x "$PYTHON_EXE" ]; then
            echo "Error: Requested --python not found or not executable: $PYTHON_EXE" >&2
            exit 1
        fi
        printf '%s\n' "$PYTHON_EXE"
        return
    fi

    # Prefer base interpreter recorded in .venv/pyvenv.cfg (never modifies .venv itself)
    local pyvenv_cfg="${REPO_ROOT}/.venv/pyvenv.cfg"
    if [ -f "$pyvenv_cfg" ]; then
        local cand
        for key in base-executable executable; do
            cand="$(awk -F'=' -v k="$key" '$1 ~ "^[[:space:]]*" k "[[:space:]]*$" { sub(/^[[:space:]]+/, "", $2); sub(/[[:space:]]+$/, "", $2); print $2; exit }' "$pyvenv_cfg")"
            if [ -n "$cand" ] && [ -x "$cand" ]; then
                printf '%s\n' "$cand"
                return
            fi
        done
    fi

    local bin
    for bin in python3.13 python3.12 python3.14 python3; do
        if command -v "$bin" >/dev/null 2>&1; then
            cand="$(command -v "$bin")"
            if "$cand" -c "import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)" >/dev/null 2>&1; then
                printf '%s\n' "$cand"
                return
            fi
        fi
    done

    echo "Error: Could not find a Python 3.12+ interpreter. Pass --python /path/to/python3." >&2
    exit 1
}

BASE_PYTHON="$(resolve_base_python)"
PY_VERSION="$("$BASE_PYTHON" --version 2>&1)"
# Same resolution as the wheel: ROLLBACK_CONTROL_BUILD_VERSION (CI release tag) > Git release tag.
PKG_VERSION="$("$BASE_PYTHON" "${REPO_ROOT}/backend.py" --print-version)"
# Info.plist bundle versions must be numeric (MAJOR.MINOR.PATCH); drop any pre/dev/local suffix.
BUNDLE_VERSION="$(printf '%s' "$PKG_VERSION" | sed -E 's/^([0-9]+\.[0-9]+\.[0-9]+).*/\1/')"

if [ -z "$BUILD_VENV_DIR" ]; then
    BUILD_VENV_DIR="/tmp/rollback_control_build_venv_${PROFILE}"
fi
BUILD_PYTHON="${BUILD_VENV_DIR}/bin/python"

echo "Repository root : ${REPO_ROOT}"
echo "Base Python     : ${BASE_PYTHON} (${PY_VERSION})"
echo "Package version : ${PKG_VERSION}"
echo "Build profile   : ${PROFILE}"
echo "Target arch     : ${EFFECTIVE_ARCH} (host: ${HOST_ARCH})"
echo "App / DMG / ZIP : ${APP_NAME}.app -> ${APP_NAME}-macos-${EFFECTIVE_ARCH}-${PROFILE}.{dmg,zip}"

CREATED_TEMP_VENV="0"
SMOKE_MOUNT=""
SMOKE_DIR=""

cleanup() {
    if [ -n "$SMOKE_MOUNT" ] && [ -d "$SMOKE_MOUNT" ]; then
        hdiutil detach "$SMOKE_MOUNT" -quiet >/dev/null 2>&1 || true
    fi
    if [ -n "$SMOKE_DIR" ] && [ -d "$SMOKE_DIR" ]; then
        rm -rf "$SMOKE_DIR"
    fi
    if [ "$CREATED_TEMP_VENV" = "1" ] && [ "$KEEP_BUILD_VENV" != "1" ] && [ "$REUSE_BUILD_VENV" != "1" ]; then
        rm -rf "$BUILD_VENV_DIR"
    fi
}
trap cleanup EXIT

if [ "$REUSE_BUILD_VENV" != "1" ] && [ "$SKIP_INSTALL_DEPS" != "1" ]; then
    if [ -d "$BUILD_VENV_DIR" ]; then
        echo "==> Removing previous temporary build venv: ${BUILD_VENV_DIR}"
        rm -rf "$BUILD_VENV_DIR"
    fi
    echo "==> Create isolated temporary build venv"
    "$BASE_PYTHON" -m venv "$BUILD_VENV_DIR"
    CREATED_TEMP_VENV="1"
elif [ ! -x "$BUILD_PYTHON" ]; then
    echo "==> Create isolated temporary build venv"
    "$BASE_PYTHON" -m venv "$BUILD_VENV_DIR"
    CREATED_TEMP_VENV="1"
else
    echo "==> Reusing isolated build venv: ${BUILD_VENV_DIR}"
fi

echo "==> Install rollback_control non-editably into isolated build venv"
"$BUILD_PYTHON" -m pip install --no-build-isolation --force-reinstall --no-deps "$REPO_ROOT"

if [ "$SKIP_INSTALL_DEPS" != "1" ]; then
    if [ "$PROFILE" = "enterprise" ]; then
        echo "==> Install optional PostgreSQL & MySQL drivers into isolated build venv"
        # rollback_control is already installed above with --no-deps; install only the [db] driver
        # dependencies as prebuilt wheels (never pass --no-build-isolation to third-party packages
        # like cryptography, which dropped macOS x86_64 wheels and would otherwise fail trying to
        # build from sdist with maturin).
        DB_REQS=()
        while IFS= read -r req; do
            [ -n "$req" ] && DB_REQS+=("$req")
        done < <("$BUILD_PYTHON" -c "import pathlib, sys, tomllib; print('\n'.join(tomllib.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))['project']['optional-dependencies']['db']))" "${REPO_ROOT}/pyproject.toml")
        if [ "${#DB_REQS[@]}" -eq 0 ]; then
            echo "Error: Could not resolve [db] driver requirements from pyproject.toml." >&2
            exit 1
        fi
        "$BUILD_PYTHON" -m pip install --only-binary=:all: "${DB_REQS[@]}"
    fi

    if ! "$BUILD_PYTHON" -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('PyInstaller') else 1)"; then
        echo "==> Install PyInstaller into isolated build venv"
        "$BUILD_PYTHON" -m pip install pyinstaller
    fi
fi

# Locate installed .dist-info so licenses/{LICENSE,NOTICE} and build_provenance.json are guaranteed inside the frozen bundle
DIST_INFO_DIR="$("$BUILD_PYTHON" -c "import importlib.metadata, pathlib; d = importlib.metadata.distribution('rollback_control'); print(pathlib.Path(str(d._path)).resolve())")"
if [ ! -d "$DIST_INFO_DIR" ]; then
    echo "Error: Could not locate installed rollback_control .dist-info in isolated build venv." >&2
    exit 1
fi
DIST_INFO_NAME="$(basename "$DIST_INFO_DIR")"
echo "Bundling dist-info: ${DIST_INFO_DIR} -> ${DIST_INFO_NAME}"

mkdir -p "$DIST_DIR" "$PYINSTALLER_WORK_DIR" "$PYINSTALLER_DIST_DIR"

CLI_BIN_NAME="${APP_NAME}-cli"
PYINSTALLER_ARGS=(
    -m PyInstaller
    --onefile
    --clean
    --noconfirm
    --name "$CLI_BIN_NAME"
    --distpath "$PYINSTALLER_DIST_DIR"
    --workpath "$PYINSTALLER_WORK_DIR"
    --specpath "$BUILD_DIR"
    --copy-metadata rollback_control
    --add-data "${DIST_INFO_DIR}:${DIST_INFO_NAME}"
    --collect-data rollback_control.defaults
    --hidden-import rollback_control.__main__
)

if [ "$TARGET_ARCH" != "native" ]; then
    PYINSTALLER_ARGS+=(--target-arch "$TARGET_ARCH")
fi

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

PYINSTALLER_ARGS+=("$ENTRY_SCRIPT")

echo "==> Compile standalone macOS Mach-O binary (${CLI_BIN_NAME})"
"$BUILD_PYTHON" "${PYINSTALLER_ARGS[@]}"

COMPILED_CLI="${PYINSTALLER_DIST_DIR}/${CLI_BIN_NAME}"
if [ ! -x "$COMPILED_CLI" ]; then
    echo "Error: Expected compiled macOS binary not found: ${COMPILED_CLI}" >&2
    exit 1
fi

COMPILED_ARCH_INFO="$(lipo -info "$COMPILED_CLI" 2>&1)"
echo "Compiled binary arch: ${COMPILED_ARCH_INFO}"
case "$EFFECTIVE_ARCH" in
    x86_64)
        if ! printf '%s\n' "$COMPILED_ARCH_INFO" | grep -q "x86_64"; then
            echo "Error: Expected x86_64 Mach-O binary, got: ${COMPILED_ARCH_INFO}" >&2
            exit 1
        fi
        ;;
    arm64)
        if ! printf '%s\n' "$COMPILED_ARCH_INFO" | grep -q "arm64"; then
            echo "Error: Expected arm64 Mach-O binary, got: ${COMPILED_ARCH_INFO}" >&2
            exit 1
        fi
        ;;
    universal2)
        if ! printf '%s\n' "$COMPILED_ARCH_INFO" | grep -q "x86_64" || ! printf '%s\n' "$COMPILED_ARCH_INFO" | grep -q "arm64"; then
            echo "Error: Expected universal2 (x86_64 + arm64) Mach-O binary, got: ${COMPILED_ARCH_INFO}" >&2
            exit 1
        fi
        ;;
esac

# Assemble macOS .app bundle:
# - Places the frozen Mach-O CLI at Contents/MacOS/<APP_NAME>-cli so runtime_config.py's
#   _unwrap_macos_app_bundle_dir() unwraps .app/Contents/MacOS cleanly to the host folder in Finder.
# - Places a tiny launcher wrapper at Contents/MacOS/<APP_NAME> so double-clicking the .app
#   in Finder opens macOS Terminal.app with the interactive [1-9, Q] console menu, while
#   invoking from Terminal runs the CLI directly in-place.
APP_BUNDLE="${DIST_DIR}/${APP_NAME}.app"
rm -rf "$APP_BUNDLE"
mkdir -p "${APP_BUNDLE}/Contents/MacOS" "${APP_BUNDLE}/Contents/Resources"

cp "$COMPILED_CLI" "${APP_BUNDLE}/Contents/MacOS/${CLI_BIN_NAME}"
chmod 755 "${APP_BUNDLE}/Contents/MacOS/${CLI_BIN_NAME}"

cat > "${APP_BUNDLE}/Contents/MacOS/${APP_NAME}" <<EOF
#!/bin/sh
set -eu
DIR="\$(cd "\$(dirname "\$0")" && pwd)"
CLI_BIN="\${DIR}/${CLI_BIN_NAME}"

# If invoked from a terminal or with CLI arguments, run directly in-place.
if [ -t 0 ] || [ "\$#" -gt 0 ]; then
    exec "\$CLI_BIN" "\$@"
fi

# When double-clicked in Finder (no TTY attached), launch inside Terminal.app so
# the interactive [1-9, Q] console menu opens and remains usable.
exec /usr/bin/osascript - "\$CLI_BIN" <<'APPLESCRIPT'
on run argv
    set binPath to item 1 of argv
    tell application "Terminal"
        activate
        do script (quoted form of binPath)
    end tell
end run
APPLESCRIPT
EOF
chmod 755 "${APP_BUNDLE}/Contents/MacOS/${APP_NAME}"

cat > "${APP_BUNDLE}/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleDevelopmentRegion</key>
    <string>en</string>
    <key>CFBundleDisplayName</key>
    <string>${APP_NAME}</string>
    <key>CFBundleExecutable</key>
    <string>${APP_NAME}</string>
    <key>CFBundleIdentifier</key>
    <string>io.rollbackcontrol.cli</string>
    <key>CFBundleInfoDictionaryVersion</key>
    <string>6.0</string>
    <key>CFBundleName</key>
    <string>${APP_NAME}</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleShortVersionString</key>
    <string>${BUNDLE_VERSION}</string>
    <key>CFBundleVersion</key>
    <string>${BUNDLE_VERSION}</string>
    <key>LSMinimumSystemVersion</key>
    <string>12.0</string>
    <key>NSHighResolutionCapable</key>
    <true/>
</dict>
</plist>
EOF

echo "==> Signing macOS .app bundle (identity: ${CODESIGN_IDENTITY})"
if [ "$CODESIGN_IDENTITY" = "-" ]; then
    codesign --force --deep --sign - "$APP_BUNDLE"
else
    codesign --force --deep --options runtime --timestamp --sign "$CODESIGN_IDENTITY" "$APP_BUNDLE"
fi

# Stage release contents (.app bundle + LICENSE.txt + NOTICE.txt + USER_MANUAL.pdf + INSTALL_MACOS.txt)
STAGE_DIR="${BUILD_DIR}/dmg_stage_${APP_NAME}_${EFFECTIVE_ARCH}_${PROFILE}"
rm -rf "$STAGE_DIR"
mkdir -p "$STAGE_DIR"

cp -R "$APP_BUNDLE" "${STAGE_DIR}/${APP_NAME}.app"
cp "${REPO_ROOT}/LICENSE" "${STAGE_DIR}/LICENSE.txt"
cp "${REPO_ROOT}/NOTICE" "${STAGE_DIR}/NOTICE.txt"

# Enterprise builds redistribute third-party database drivers: ship their full license texts (incl. LGPL/GPL).
LEGAL_DOCS=(LICENSE.txt NOTICE.txt)
PACKAGE_DOCS_TEXT="USER_MANUAL.pdf, LICENSE.txt, and NOTICE.txt"
if [ "$PROFILE" = "enterprise" ]; then
    echo "==> Generating THIRD_PARTY_LICENSES.txt from the bundled driver distributions"
    "$BUILD_PYTHON" "${REPO_ROOT}/packaging/third_party_licenses.py" --output "${STAGE_DIR}/THIRD_PARTY_LICENSES.txt"
    LEGAL_DOCS+=(THIRD_PARTY_LICENSES.txt)
    PACKAGE_DOCS_TEXT="USER_MANUAL.pdf, LICENSE.txt, NOTICE.txt, and THIRD_PARTY_LICENSES.txt"
fi

MANUAL_MD="${REPO_ROOT}/docs/USER_MANUAL.md"
MANUAL_PDF="${STAGE_DIR}/USER_MANUAL.pdf"
PDF_RENDERER="${REPO_ROOT}/packaging/render_manual_pdf.py"
if [ ! -f "$MANUAL_MD" ]; then
    echo "Error: Required user manual source not found: ${MANUAL_MD}" >&2
    exit 1
fi
if [ ! -f "$PDF_RENDERER" ]; then
    echo "Error: PDF manual renderer script not found: ${PDF_RENDERER}" >&2
    exit 1
fi

RELEASE_LABEL=""
if [[ "$APP_NAME" =~ (^|[-_])(v[0-9]+(\.[0-9]+)*((a|b|rc)[0-9]+)?)$ ]]; then
    RELEASE_LABEL="${BASH_REMATCH[2]}"
fi

PDF_ARGS=(
    "$PDF_RENDERER"
    --input "$MANUAL_MD"
    --output "$MANUAL_PDF"
    --page-size "$PDF_PAGE_SIZE"
)
if [ -n "$RELEASE_LABEL" ]; then
    PDF_ARGS+=(--release-label "$RELEASE_LABEL")
fi
if [ -n "$PDF_BROWSER" ]; then
    PDF_ARGS+=(--browser "$PDF_BROWSER")
fi

echo "==> Rendering USER_MANUAL.pdf from docs/USER_MANUAL.md"
"$BUILD_PYTHON" "${PDF_ARGS[@]}"

cat > "${STAGE_DIR}/INSTALL_MACOS.txt" <<EOF
rollback_control (${PKG_VERSION}) — Apple macOS Installation & First Launch
============================================================================

1. Create a writable folder in your Home directory (for example: ~/rollback-control/).
2. Copy '${APP_NAME}.app' (from this .dmg disk image or extracted .zip folder) into
   that writable folder.
   (Important: Do not run directly from a read-only mounted .dmg if you want
   editable input/ and output/ folders created right beside the app.)
3. Double-click '${APP_NAME}.app' to open the interactive Terminal console [1-9, Q].
   - If macOS Gatekeeper blocks the first launch of an unsigned build:
     Open System Settings -> Privacy & Security -> scroll to Security -> click "Open Anyway",
     or run in Terminal:
       xattr -dr com.apple.quarantine "${APP_NAME}.app"
4. Optional CLI usage from Terminal:
     ./${APP_NAME}.app/Contents/MacOS/${APP_NAME} doctor
     ./${APP_NAME}.app/Contents/MacOS/${APP_NAME} validate-config
     ./${APP_NAME}.app/Contents/MacOS/${APP_NAME} verify --suite all

See ${PACKAGE_DOCS_TEXT} in this package for full details.
EOF

# Strip any macOS extended attributes (e.g., Chrome com.apple.provenance on USER_MANUAL.pdf)
# from staged docs before packaging so neither the .dmg nor the .zip carries AppleDouble metadata.
xattr -c \
    "${STAGE_DIR}/USER_MANUAL.pdf" \
    "${LEGAL_DOCS[@]/#/${STAGE_DIR}/}" \
    "${STAGE_DIR}/INSTALL_MACOS.txt" >/dev/null 2>&1 || true

DMG_NAME="${APP_NAME}-macos-${EFFECTIVE_ARCH}-${PROFILE}.dmg"
DMG_PATH="${DIST_DIR}/${DMG_NAME}"
rm -f "$DMG_PATH"

echo "==> Creating compressed macOS disk image: ${DMG_PATH}"
# Retry hdiutil create up to 3 times to avoid transient Spotlight/CI "Resource busy" locks on macOS runners
DMG_CREATED="0"
for attempt in 1 2 3; do
    if hdiutil create \
        -volname "$APP_NAME" \
        -srcfolder "$STAGE_DIR" \
        -ov \
        -format UDZO \
        "$DMG_PATH"; then
        DMG_CREATED="1"
        break
    fi
    echo "Warning: hdiutil create attempt ${attempt} failed (retrying in 3s)..." >&2
    rm -f "$DMG_PATH"
    sleep 3
done
if [ "$DMG_CREATED" != "1" ]; then
    echo "Error: hdiutil create failed after 3 attempts." >&2
    exit 1
fi

if [ "$CODESIGN_IDENTITY" != "-" ]; then
    echo "==> Signing DMG with identity: ${CODESIGN_IDENTITY}"
    codesign --force --timestamp --sign "$CODESIGN_IDENTITY" "$DMG_PATH"
fi

# Create macOS shareable ZIP using ditto without resource forks or extended attributes so
# .app execute bits, symlinks & codesign integrity are preserved while avoiding __MACOSX/._* clutter.
ZIP_NAME="${APP_NAME}-macos-${EFFECTIVE_ARCH}-${PROFILE}.zip"
ZIP_PATH="${DIST_DIR}/${ZIP_NAME}"
rm -f "$ZIP_PATH"

echo "==> Creating shareable macOS archive (ditto): ${ZIP_PATH}"
ditto -c -k --norsrc --noextattr "$STAGE_DIR" "$ZIP_PATH"

# Fail-closed verification of shareable ZIP contents
"$BASE_PYTHON" - "$ZIP_PATH" "$APP_NAME" "${LEGAL_DOCS[@]}" <<'PY'
import pathlib, sys, zipfile

zip_path = pathlib.Path(sys.argv[1])
app_name = sys.argv[2]
if not zip_path.is_file():
    raise SystemExit(f"Expected macOS ZIP archive not found: {zip_path}")

with zipfile.ZipFile(zip_path, "r") as zf:
    names = set(zf.namelist())
    appledouble = sorted(
        n for n in names
        if n.startswith("__MACOSX/") or pathlib.PurePosixPath(n).name.startswith("._")
    )
    if appledouble:
        raise SystemExit(f"macOS ZIP contains unwanted AppleDouble/__MACOSX entries: {appledouble[:5]}")
    for required in (*sys.argv[3:], "USER_MANUAL.pdf", "INSTALL_MACOS.txt"):
        if required not in names:
            raise SystemExit(f"macOS ZIP missing required entry '{required}': {zip_path}")
    if "USER_MANUAL.md" in names:
        raise SystemExit(f"macOS ZIP should bundle USER_MANUAL.pdf instead of raw USER_MANUAL.md: {zip_path}")
    app_launcher = f"{app_name}.app/Contents/MacOS/{app_name}"
    if app_launcher not in names:
        raise SystemExit(f"macOS ZIP missing app launcher '{app_launcher}': {zip_path}")
    pdf_bytes = zf.read("USER_MANUAL.pdf")
    if len(pdf_bytes) < 16384 or not pdf_bytes.startswith(b"%PDF-"):
        raise SystemExit(f"macOS ZIP USER_MANUAL.pdf failed PDF validation ({len(pdf_bytes)} bytes)")
PY
echo "  [PASS] Verified macOS ZIP entries (${APP_NAME}.app, LICENSE.txt, NOTICE.txt, USER_MANUAL.pdf, INSTALL_MACOS.txt; zero __MACOSX metadata)."

CHECKSUM_PATH="${DIST_DIR}/SHA256SUMS-macos.txt"
(cd "$DIST_DIR" && shasum -a 256 "$DMG_NAME" "$ZIP_NAME" > "$CHECKSUM_PATH")

if [ "$SKIP_SMOKE_TEST" != "1" ]; then
    echo "==> Running isolated clean-room DMG smoke test (no Python on PATH)..."
    SMOKE_DIR="$(mktemp -d /tmp/rc_dmg_smoke_XXXXXX)"
    SMOKE_MOUNT="${SMOKE_DIR}/mnt"
    SMOKE_WORK="${SMOKE_DIR}/work"
    SMOKE_HOME="${SMOKE_DIR}/home"
    mkdir -p "$SMOKE_MOUNT" "$SMOKE_WORK" "$SMOKE_HOME"

    hdiutil attach "$DMG_PATH" -mountpoint "$SMOKE_MOUNT" -nobrowse -readonly -quiet
    for dmg_doc in "${LEGAL_DOCS[@]}" USER_MANUAL.pdf INSTALL_MACOS.txt; do
        if [ ! -f "${SMOKE_MOUNT}/${dmg_doc}" ]; then
            echo "Error: Mounted macOS DMG is missing expected file: ${dmg_doc}" >&2
            exit 1
        fi
    done
    cp -R "${SMOKE_MOUNT}/${APP_NAME}.app" "${SMOKE_WORK}/${APP_NAME}.app"
    hdiutil detach "$SMOKE_MOUNT" -quiet
    SMOKE_MOUNT=""

    SMOKE_LAUNCHER="${SMOKE_WORK}/${APP_NAME}.app/Contents/MacOS/${APP_NAME}"
    run_smoke_cmd() {
        local label="$1"
        shift
        echo "  [SMOKE] ${APP_NAME} ${label}"
        local out
        if ! out="$(cd "$SMOKE_WORK" && env -i HOME="$SMOKE_HOME" PATH="/usr/bin:/bin:/usr/sbin:/sbin" LANG="en_US.UTF-8" "$SMOKE_LAUNCHER" "$@" 2>&1)"; then
            echo "$out"
            echo "Error: Clean-room macOS smoke test failed: ${APP_NAME} ${label}" >&2
            exit 1
        fi
        if [ "$1" = "doctor" ]; then
            if ! printf '%s\n' "$out" | grep -q "Standalone Frozen Executable"; then
                echo "$out"
                echo "Error: Expected 'Standalone Frozen Executable' in doctor output." >&2
                exit 1
            fi
            # Enterprise: the frozen app itself must load every bundled PostgreSQL / MySQL driver (incl. libpq).
            if [ "$PROFILE" = "enterprise" ]; then
                local driver_line
                driver_line="$(printf '%s\n' "$out" | grep -m1 "Database Drivers:" || true)"
                if ! printf '%s\n' "$driver_line" | grep -Eq '^\[PASS\] Database Drivers: PostgreSQL ready .* \| MySQL ready '; then
                    echo "$out"
                    echo "Error: Enterprise build cannot load its bundled database drivers: '${driver_line}'" >&2
                    exit 1
                fi
                echo "  [PASS] ${driver_line}"
            fi
        fi
    }

    run_smoke_cmd "--version" --version
    run_smoke_cmd "doctor" doctor
    run_smoke_cmd "validate-config" validate-config
    run_smoke_cmd "demo --scenario S01 --mode mock" demo --scenario S01 --mode mock
    run_smoke_cmd "demo --scenario S02 --mode mock" demo --scenario S02 --mode mock
    run_smoke_cmd "demo --scenario S14 --mode mock" demo --scenario S14 --mode mock
    run_smoke_cmd "demo --scenario S24 --mode mock" demo --scenario S24 --mode mock
    run_smoke_cmd "run --workflow S05 --mode mock" run --workflow S05 --mode mock
    run_smoke_cmd "verify --suite all" verify --suite all

    for expected in runtime.json input output output/acceptance_verification.json; do
        if [ ! -e "${SMOKE_WORK}/${expected}" ]; then
            echo "Error: Clean-room macOS smoke test missing expected unwrapped workspace artifact: ${expected}" >&2
            exit 1
        fi
    done

    "$BASE_PYTHON" - "${SMOKE_WORK}/output/acceptance_verification.json" <<'PY'
import json, pathlib, sys
acc = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
if acc.get("overall_status") != "PASSED":
    raise SystemExit(f"Acceptance overall_status={acc.get('overall_status')!r}, expected 'PASSED'")
gate6 = next((g for g in acc.get("documentary_gates", []) if g.get("item") == 6), None)
if not gate6 or gate6.get("status") != "PASS":
    raise SystemExit(f"Gate 6 did not PASS inside macOS .app bundle: {gate6!r}")
PY
    echo "  [PASS] Clean-room macOS DMG smoke test passed (5/5 automated checks + Gate 6 MIT license + .app unwrap + all scenarios S01/S02/S14/S24/S05)."

    # Also verify macOS ZIP extraction via ditto preserves executable permissions & runs cleanly
    SMOKE_ZIP_WORK="${SMOKE_DIR}/zip_work"
    SMOKE_ZIP_HOME="${SMOKE_DIR}/zip_home"
    mkdir -p "$SMOKE_ZIP_WORK" "$SMOKE_ZIP_HOME"
    ditto -x -k "$ZIP_PATH" "$SMOKE_ZIP_WORK"
    ZIP_APP="${SMOKE_ZIP_WORK}/${APP_NAME}.app"
    ZIP_LAUNCHER="${ZIP_APP}/Contents/MacOS/${APP_NAME}"
    if [ ! -x "$ZIP_LAUNCHER" ]; then
        echo "Error: Extracted macOS ZIP did not preserve execute bit on ${ZIP_LAUNCHER}" >&2
        exit 1
    fi
    codesign --verify --deep --strict "$ZIP_APP"
    if ! (cd "$SMOKE_ZIP_WORK" && env -i HOME="$SMOKE_ZIP_HOME" PATH="/usr/bin:/bin:/usr/sbin:/sbin" LANG="en_US.UTF-8" "$ZIP_LAUNCHER" doctor >/dev/null 2>&1); then
        echo "Error: Extracted macOS ZIP clean-room doctor check failed." >&2
        exit 1
    fi
    echo "  [PASS] Clean-room macOS ZIP smoke test passed (ditto extraction + executable .app + docs)."
fi

DMG_SIZE="$(du -sh "$DMG_PATH" | awk '{print $1}')"
ZIP_SIZE="$(du -sh "$ZIP_PATH" | awk '{print $1}')"
echo ""
echo "================================================================================"
echo "MACOS BUILD COMPLETE (${PROFILE} / ${EFFECTIVE_ARCH})"
echo "  App Bundle    : ${APP_BUNDLE}"
echo "  Disk Image    : ${DMG_PATH} (${DMG_SIZE})"
echo "  Shareable ZIP : ${ZIP_PATH} (${ZIP_SIZE})"
echo "  Checksums     : ${CHECKSUM_PATH}"
echo "================================================================================"
