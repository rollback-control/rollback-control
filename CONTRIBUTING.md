# Contributing to `rollback_control`

Thank you for your interest in contributing to `rollback_control`! We welcome contributions that improve correctness, documentation, provider adapter coverage, and benchmark verification.

---

## 1. Contributor License Agreement & Rights Authority

All contributions to `rollback_control` are distributed under the **MIT License** (see [LICENSE](LICENSE) and [NOTICE](NOTICE)).
By submitting a pull request, you represent and warrant that:
1. You are the sole author of the contribution or are authorized by your employer or institution to submit the contribution under the MIT License.
2. The submission does not incorporate confidential, proprietary, or patented materials without explicit licensing authority.
3. Every commit includes a Developer Certificate of Origin (DCO) sign-off (`git commit -s`).
4. Core runtime modules under `src/rollback_control/` remain **zero-dependency Python standard library** code under the MIT License. Optional database drivers (`psycopg`, `pymysql`, `cryptography`, `dbutils`) carry separate upstream licenses (see [NOTICE](NOTICE)) and must remain optional and lazily imported inside their respective storage backend modules. The `-enterprise` release packages bundle these drivers and ship their full license texts in `THIRD_PARTY_LICENSES.txt`; if you add, remove or replace a bundled driver, update `BUNDLED_DISTRIBUTIONS` in `packaging/third_party_licenses.py` (and `packaging/licenses/` for any license text not shipped inside the wheel) together with [NOTICE](NOTICE), or the enterprise build fails.

---

## 2. Development Setup

**macOS / Linux (`zsh` / `bash`):**
```bash
# Clone the repository
git clone https://github.com/rollback-control/rollback-control.git
cd rollback-control

# Create isolated environment (Python 3.12+)
python3 -m venv .venv
source .venv/bin/activate

# Install in editable mode (zero third-party runtime dependencies)
pip install --no-build-isolation -e .

# Optional: install dev verification tools (and optional DB drivers if testing PostgreSQL/MySQL)
pip install pytest ruff mypy
# pip install "psycopg[binary,pool]>=3.2.0"
# pip install "pymysql>=1.1.0" "cryptography>=42.0.0" "dbutils>=3.1.0"

# Validate workspace config, diagnostics, tests, lint, and static types
python -m rollback_control validate-config
python -m rollback_control doctor
python packaging/check_runtime_defaults.py
python -m pytest tests -v             # Zero-dependency fallback: python tests/run_tests.py
python -m ruff check src tests backend.py packaging
python -m mypy src backend.py packaging
python -m rollback_control verify --suite acceptance
```

**Windows (PowerShell):** Replace `python3 -m venv .venv` / `source .venv/bin/activate` with `python -m venv .venv` and `.\.venv\Scripts\Activate.ps1` (if Application Control blocks `.venv\Scripts\*.exe` shims, invoke tools via `.\.venv\Scripts\python.exe -m <tool>`).

---

## 3. Code Standards & Pull Request Guidelines

1. **Maintain Invariant Integrity:** Any change to Gate 1 authorization, Gate 2 dispatch claim, pre-dispatch inverse plans, credit exposure accounting, or storage locking/triggers must include executable negative tests demonstrating invariant preservation.
2. **Deterministic Simulation:** Tests and benchmarks must remain deterministic using fixed seeds and standard libraries.
3. **No External Secrets:** Never commit real API keys, credentials, production tokens, `.env` files, `runtime.local.json`, or a repo-root `runtime.json` pointed at your own database (menu `[9]` saves personal settings in the gitignored `runtime.local.json` automatically; CI checks `runtime.json` with `python packaging/check_runtime_defaults.py`, and `--fix` restores the defaults); `rollback-control validate-config` rejects embedded secrets fail-closed. Database passwords belong in `ROLLBACK_CONTROL_DB_PASSWORD_MYSQL` / `ROLLBACK_CONTROL_DB_PASSWORD_POSTGRESQL` (or the shared `ROLLBACK_CONTROL_DB_PASSWORD`), a gitignored `.env`, or the interactive prompt.
4. **Schema, Defaults & Documentation Sync:** Keep SQLite, PostgreSQL, and MySQL DDLs aligned in `src/rollback_control/storage/schema.py`, keep repo-root `runtime.json` / `input/` aligned with `src/rollback_control/defaults/`, update `docs/USER_MANUAL.md` / `README.md` for public API or schema changes, and do not commit generated trace folders under `output/` (only `output/.gitkeep` is tracked).
5. **Never Hard-Code a Version:** The Git release tag (`vX.Y.Z`, created automatically by CI on merge to `main`) is the only version source. Do not add a version to `pyproject.toml`, `CITATION.cff`, docs, or code; use `python backend.py --print-version` to see the version your checkout builds as. To merge without publishing a release (e.g. docs-only PRs), squash-merge with `[skip release]` in the commit title, or mark every commit in the PR with `[skip release]` (a merge commit is then skipped too; one unmarked commit still releases).
