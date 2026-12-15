"""
CI check: the tracked repo-root `runtime.json` must contain only the default settings.

Personal database settings belong in the gitignored `runtime.local.json`, which the application creates and uses
automatically in a source checkout. Only the names of changed fields are printed, never their values.

    python packaging/check_runtime_defaults.py          # check (exit code 1 when something must be fixed)
    python packaging/check_runtime_defaults.py --fix    # restore the default runtime.json
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from rollback_control.runtime_config import standard_runtime_settings, write_runtime_settings  # noqa: E402

_FIX_COMMAND = "python packaging/check_runtime_defaults.py --fix"


def changed_fields(actual: Any, expected: Any, prefix: str = "") -> list[str]:
    """Dotted names of every field that was added, removed or changed."""
    if not isinstance(actual, dict) or not isinstance(expected, dict):
        return [] if actual == expected else [prefix or "(whole file)"]
    names: list[str] = []
    for key in sorted({*actual, *expected}):
        name = f"{prefix}.{key}" if prefix else key
        if key in actual and key in expected:
            names += changed_fields(actual[key], expected[key], name)
        else:
            names.append(name)
    return names


def tracked_personal_files(root: Path) -> list[str]:
    """Personal files that were added to Git despite .gitignore (empty outside a Git checkout)."""
    try:
        result = subprocess.run(
            ["git", "ls-files", "--", "runtime.local.json", "runtime*.json.bak"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return []
    return result.stdout.split() if result.returncode == 0 else []


def _report(message: str, file: str) -> None:
    print(f"[FAIL] {message}")
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::error file={file}::{message}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check that the tracked runtime.json has the default settings.")
    parser.add_argument("--fix", action="store_true", help="restore the default runtime.json")
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="repository root (default: this checkout)")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    runtime_file = root / "runtime.json"
    expected = standard_runtime_settings(runtime_file)

    if args.fix:
        write_runtime_settings(runtime_file, expected)
        print("[FIXED] runtime.json now has the default settings. Commit it.")

    failed = False
    try:
        changed = changed_fields(json.loads(runtime_file.read_text(encoding="utf-8-sig")), expected)
    except (OSError, ValueError):
        changed = ["(missing or not valid JSON)"]
    if changed:
        failed = True
        _report(f"runtime.json must contain only the default settings. Changed: {', '.join(changed)}", "runtime.json")
        print(f"  To fix it, run: {_FIX_COMMAND}   and commit the result.")
        print("  Keep your own database settings in runtime.local.json (menu [9] creates it; Git ignores it).")
        print("  Values already pushed stay in the Git history; remove them there too if they are confidential.")
    for name in tracked_personal_files(root):
        failed = True
        _report(f"{name} holds personal settings and must not be committed.", name)
        print(f"  To fix it, run: git rm --cached {name}   and commit the result.")
    if not failed:
        print("[PASS] runtime.json has the default settings.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
