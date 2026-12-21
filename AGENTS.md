# AGENTS.md

Guidance for AI coding agents and contributors working in `rollback_control` — a zero-dependency Python (`>=3.12`) distributed recovery controller implementing retained obligations, two-gate atomic authorization, and pluggable relational persistence (`SQLite`, `PostgreSQL 15+`, `MySQL 8.0+`).

## Project Structure

```text
rollback-control/
├── pyproject.toml                  # PEP 517/660 metadata (MIT; dynamic version & classifiers), extras, ruff/mypy/pytest config
├── backend.py                      # Pure-stdlib PEP 517/660 build backend (Git-tag version, extras metadata, fail-closed LICENSE/NOTICE bundling, clean sdist)
├── LICENSE / NOTICE / CITATION.cff / ADOPTERS.md / CONTRIBUTING.md / SECURITY.md  # MIT license, notices, adopters & governance docs
├── runtime.json                    # Repo-root workspace config (schema v1.1; memory SQLite default)
├── input/                          # Tracked workspace configs/, policies/, templates/, manifests/, workflows/
├── output/                         # Generated run traces & reports (gitignored except .gitkeep)
├── docs/USER_MANUAL.md             # Formal Gate 1/Gate 2 contracts, diagrams & runbooks
├── examples/                       # Standalone scripts (quickstart.py, s14_demo.py, s24_demo.py)
├── packaging/                      # Frozen entrypoint (entry.py), Windows/macOS/Linux builders, smoke_test_databases.sh, release_version.py, render_manual_pdf.py,
│                                   # check_runtime_defaults.py (CI), third_party_licenses.py (THIRD_PARTY_LICENSES.txt) & licenses/ (texts no wheel ships)
├── .github/workflows/              # Linux/Windows CI (ci.yml), path-filtered PR + post-release main macOS CI (ci-macos.yml), out-of-band macOS runner recovery (macos-runner-recovery.yml) & unified Windows/macOS/Linux standalone builds + Releases (build-binaries.yml)
├── src/rollback_control/           # Core src-layout package (stdlib-only runtime)
│   ├── cli.py & __main__.py        # CLI & interactive menu [0-9, R, Q] (init, validate-config, doctor, demo, run, traces, reviews, verify, benchmark)
│   │                               # incl. the [9] database wizard (saved connections, test before save, create-if-missing) & [R] reset
│   ├── _scm_version.py             # Stdlib-only version resolver (Git release tag is the single version source)
│   ├── runtime_config.py           # 4-tier workspace discovery, 3-tier secret lookup (db_password_variable_names), session-only
│   │                               # menu passwords & 4-layer fail-closed validator
│   ├── workspace_database.py       # Keeps a workspace on the database of its first run (record, check, confirmed switch)
│   ├── core/                       # WorkflowCompiler (3-color DFS), CoordinatorLedger, CredentialHoldingGateway,
│   │                               # CompensationController, RetryController, EvidenceVerifierRegistry (predicates.py),
│   │                               # ClockAuthority, EvidenceSigner (security.py), TelemetrySink, BoundedLRUCache, models.py
│   ├── storage/                    # StorageBackend protocol & factory (protocol.py), StorageError hierarchy (errors.py),
│   │                               # 20-table/2-trigger/9-index DDLs (schema.py), SQLiteStorageEngine (sqlite_*.py),
│   │                               # RelationalStorageBase, PostgresStorageEngine, MySQLStorageEngine, provisioning.py (lazy
│   │                               # driver checks, doctor driver report, connection probe, create-database-if-missing)
│   ├── adapters/                   # 7 provider capability manifests, AdapterRegistry, TransportPolicy & provider adapters
│   ├── reconciliation/             # Conserved-capacity credit exposure ledger & consumable evidence lots
│   ├── scenarios/                  # Typed config & TraceSink (config.py), S01/S02/S14/S24 demos & playbook_runner.py (S05)
│   ├── simulation/                 # Isolated ground-truth oracle & fault simulator (ground_truth.py)
│   ├── verification/               # Automated acceptance suite (acceptance.py)
│   ├── benchmarks/                 # Baseline comparison & 5-factor ablation suite
│   └── defaults/                   # Bundled canonical runtime.json & input/* templates
└── tests/                          # test_*.py unittest modules (incl. test_docs_sync.py) + stdlib run_tests.py; live_database_checks.py is manual only, never CI
```

## Environment Setup (`.venv`)

Use Python `>=3.12` in a local `.venv` at the repository root. Core runtime has **zero third-party dependencies**.

**Windows (PowerShell):**
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install --no-build-isolation -e .
pip install pytest ruff mypy
```

**macOS / Linux (`bash` / `zsh`):**
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install --no-build-isolation -e .
pip install pytest ruff mypy
```

**Optional database drivers** (only needed for live PostgreSQL / MySQL runs):
```bash
pip install "psycopg[binary,pool]>=3.2.0"                          # PostgreSQL 15+
pip install "pymysql>=1.1.0" "cryptography>=42.0.0" "dbutils>=3.1.0"  # MySQL 8.0+
```

> **Windows note:** If Windows Application Control blocks `.venv\Scripts\*.exe` shims, invoke tools through `.\.venv\Scripts\python.exe -m <tool>` (e.g., `python -m pytest`, `python -m ruff`, `python -m mypy`, `python -m rollback_control`).  
> **Offline / `backend.py` note:** `backend.py` emits standard `Provides-Extra` / `Requires-Dist` metadata from `pyproject.toml` (so `pip install --no-build-isolation -e ".[db]"` works online); in offline environments, install optional dev/DB packages explicitly from local wheels with `pip install ...`.

## Verification Commands

Run these from the repository root with `.venv` active (or prefixed with `.\.venv\Scripts\python.exe` / `.venv/bin/python`):

```bash
# 1. Unit & integration tests (all tests/test_*.py modules)
python -m pytest tests -v
# Zero-dependency fallback: python tests/run_tests.py

# 2. Lint (configured in pyproject.toml: py312, line-length 120)
python -m ruff check src tests backend.py packaging

# 3. Static type checking (configured in pyproject.toml: py312, no_implicit_optional)
python -m mypy src backend.py packaging

# 4. 4-layer fail-closed workspace & config validation
python -m rollback_control validate-config

# 5. The tracked runtime.json has only default settings (--fix restores them)
python packaging/check_runtime_defaults.py
```

CI runs all five commands plus `doctor` and the acceptance suite on `ubuntu-latest` and `windows-latest` on every PR and `main` push (`.github/workflows/ci.yml`), and on `macos-15-intel` (Python 3.12 and 3.13 sequentially on one explicit Intel macOS runner outside GitHub's congested `macOS arm64` pool, chained after `build-binaries.yml` on `main` pushes so `main` never requests two macOS VMs at once, with out-of-band `ubuntu-latest` cross-pool recovery in `.github/workflows/macos-runner-recovery.yml` if a hosted macOS runner fails acquisition) on PRs touching packaging/workflows/CLI/runtime-config/storage paths and on every `main` merge (`.github/workflows/ci-macos.yml`); keep every test platform-neutral (no hard-coded path separators, resolve temp paths before comparing them, since macOS temp folders resolve from `/var` to `/private/var`).

Additional smoke checks when modifying CLI, scenarios, storage, or packaging:
```bash
python -m rollback_control doctor
python -m rollback_control verify --suite acceptance
```

## Architectural & Contribution Guardrails

- **Zero-dependency core:** Never add third-party imports to required runtime paths in `src/rollback_control/`; external DB drivers (`psycopg`, `pymysql`, `cryptography`, `dbutils`) must remain optional and lazily imported inside their backend modules.
- **MIT license & packaging parity:** Keep `LICENSE`, `NOTICE` (including optional third-party DB driver license notices), `pyproject.toml`, `backend.py`, `CITATION.cff`, `CONTRIBUTING.md`, `packaging/entry.py`, `packaging/third_party_licenses.py` (`BUNDLED_DISTRIBUTIONS`, `EXTRA_TEXTS`), `packaging/licenses/`, and Gate 6 (`src/rollback_control/verification/acceptance.py`) aligned; refresh `.venv` editable metadata (`pip install --no-build-isolation --no-deps -e .`) after changing `backend.py`, `pyproject.toml`, `LICENSE`, or `NOTICE`.
- **Tag-derived versioning:** The Git release tag (`vX.Y.Z`, created by CI) is the only version source. Never hard-code a version in `pyproject.toml` (`dynamic = ["version", "classifiers"]`), `CITATION.cff`, README, `backend.py` or fallbacks; resolve it via `src/rollback_control/_scm_version.py` (`ROLLBACK_CONTROL_BUILD_VERSION` > sdist `PKG-INFO` > `git describe` > `.git_archival.txt` > `0.0.0+unknown`) or `python backend.py --print-version`. Do not name a release tag in `README.md`, `docs/USER_MANUAL.md` or this file either: describe the behaviour ("older releases") and use `vX.Y.Z` in examples. Trove classifiers live in `[tool.rollback_control]`; `Development Status` is derived from the version and capped by `max-development-status`. Untagged commits build as `X.Y.(Z+1).devN+g<sha>`; re-run `pip install --no-build-isolation --no-deps -e .` to refresh an editable install's `__version__`.
- **Invariant safety:** Changes to Gate 1 authorization, Gate 2 dispatch-claim, pre-dispatch inverse plans, credit exposure accounting, or storage locking/triggers must remain deterministic and include negative tests proving invariants hold.
- **Closing obligations needs proof:** Only the types in `PROOF_FREE_OBLIGATION_TYPES` (`storage/sqlite_base.py`) may be closed directly through `register_obligation()`; every other type, including an unknown one, needs a verifier. Do not add a type to that list unless closing it without evidence is safe. A stored type may change only from proof-free to one that needs proof, never back. `persist_obligation()` and `atomic_persist_compiled_workflow()` must apply `merged_obligation()`, and `atomic_resolve_original_obligation()` must refuse `CUSTOMER_CREDIT`, **inside** the write transaction on SQLite, PostgreSQL and MySQL: a check made before the transaction can be overtaken by another worker. Name cross-engine tests `*_on_any_engine` and use `_credit_engines()`, so that the manual live checks repeat them.
- **A refund closes only on its exact amount:** `verify_and_resolve_customer_credit()` requires `expected_amount`, taken from the refund instruction and never from the posting (S05 reads it with `refund_instruction_terms()` from the stored outbox row), and `check_issuer_posting_evidence()` refuses any other amount (`POSTING_AMOUNT_SHORT` / `POSTING_AMOUNT_EXCESS`); postings are never added up, and every refused one is logged as `ISSUER_POSTING_REJECTED`. A credit named by route alone is held (`AMBIGUOUS_CREDIT_HELD`, `ambiguous_credit_claimants()`) while another refund of the payment is open, inside `atomic_resolve_customer_credit()` on all three engines.
- **Trace references name one refund:** `record_processor_refund_reference()` accepts only signed processor evidence (`VERIFIER_PROCESSOR_REFUND_STATUS`) whose payment, amount, currency and `idempotency_key` equal the stored outbox row, with an `AVAILABLE` reference and a confirmed processor refund. `trace_reference_record_refusal()` decides inside `atomic_record_refund_trace_reference()`, and `trace_reference_refusal()` inside `atomic_resolve_customer_credit()` before the ambiguity hold, on all three engines (`registry_state` locked first on PostgreSQL / MySQL). References are normalized by `normalized_trace_reference()` and compared in Python, because MySQL's default collation ignores case.
- **Held credits close only by signed review:** `_hold_credit_for_review()` queues a posting only for a reason in `HELD_CREDIT_REASONS` (or `REFUND_ALREADY_RESOLVED`, as a follow-up credit), and `check_issuer_posting_evidence()` checks the amount only after the signature, so a forged posting is never queued. `decide_held_credit_review()` verifies every approval (`VERIFIER_MANUAL_CREDIT_REVIEW`, one registered key per reviewer, signing the `decision_digest`); `held_credit_review_refusal()` and `issuer_credit_conflict()` decide inside `atomic_decide_held_credit_review()` on all three engines (`registry_state` locked first on PostgreSQL / MySQL). The reviewer verifier never proves an original effect, so an approval cannot close an obligation any other way. Changing who may close, or how many reviewers a reason needs, belongs in `held_credit_review_refusal()` only; the current rules are provisional pending supervisor confirmation. Never close a held refund automatically after a timeout.
- **A refund's credit always has an owner:** inside `atomic_resolve_customer_credit()` on all three engines, a route-only credit is also held while `unregistered_refund_claimants()` finds a sent refund of the payment (`REFUND_SENT_DISPATCH_STATES`) whose execution has no `CUSTOMER_CREDIT` obligation for it; read every customer-credit obligation of the tenant in **one** query, because two reads under READ COMMITTED could miss a refund registered between them. With `require_registered_refund_obligation` (S05 playbook), Gate 1 applies `refund_obligation_refusal()` inside its transaction. A genuine credit for a refund that is already `RESOLVED` goes to the review's `follow_up` list (`held_credit_write()`), never to the refund; `acknowledge_credit_follow_up()` changes no obligation, evidence or refund total.
- **Dispute corrections are ordered:** inside `atomic_record_dispute_notification()` on all three engines, after the repeat check, `dispute_notice_refusal()` refuses a correction whose signed `observation_sequence` is not newer than the saved proof's, a notice already stored, and an `evidence_id` reused for other signed content, raising `DisputeNoticeRefused` so that nothing is stored. A notice without an `evidence_id` is named after its signed content, so each version keeps its own proof.
- **Registering a payment again loses nothing:** `persist_credit_exposure()` creates an account; for an existing one it may change only `max_allowable_credit`, never refund totals or rows of `processor_refund_confirmations`. It must also keep an existing dispute block and apply every row of `dispute_exposure_estimates` for the payment, and `atomic_record_dispute_notification()` must count them together (`saved_dispute_exposure()`) and treat a repeat as no change (`is_repeated_dispute()`), inside the write transaction on all three engines. On PostgreSQL and MySQL both lock `registry_state` first, because a notice for a payment without an account shares no other row with the account's creation.
- **Schema & config parity:** Keep SQLite, PostgreSQL, and MySQL DDLs aligned in `src/rollback_control/storage/schema.py` (20 tables, 2 immutability triggers, 9 indexes), and keep repo-root `runtime.json` / `input/` aligned with `src/rollback_control/defaults/` when changing schemas or default bundles.
- **No emojis:** Never add emojis to any file, including `.md` files, code, comments, tests, configuration, templates, CLI output and generated documents. Use plain text instead, such as `[PASS]`, `[WARN]` or `[FAIL]`.
- **Secret hygiene:** Never commit plaintext credentials, tokens, `.env` files, or `runtime.local.json`; `validate-config` rejects embedded secrets in JSON configs fail-closed.
- **Workspace & test CWD hygiene:** Do not commit generated trace folders under `output/` (only `output/.gitkeep` is tracked). Because repo-root `./runtime.json` takes precedence over the saved active-workspace pointer during CWD discovery, tests exercising `init`/workspace discovery must `os.chdir()` into an isolated temp directory (never run against repo-root `output/`).
- **Release editions, bundled-driver licenses, Linux & macOS Intel CI:** Every automatic release builds the unified `enterprise` standalone edition (SQLite + PostgreSQL + MySQL drivers bundled) for Windows, macOS and Linux x86_64, alongside the pure-MIT zero-dependency Python wheel/sdist (the local build scripts and manual workflow dispatch still support `offline` for custom SQLite-only builds). Enterprise packages must ship `THIRD_PARTY_LICENSES.txt`, generated by `packaging/third_party_licenses.py`, which fails the build if a bundled distribution is not installed or ships no license file. When adding, removing or replacing a bundled driver, update `BUNDLED_DISTRIBUTIONS` (and `EXTRA_TEXTS` for licenses not shipped in a wheel, including the native libraries in `psycopg_binary.libs/` / `.dylibs/`), `NOTICE`, and all three build scripts' driver lists and enterprise driver smoke check. In `build_windows_exe.ps1`, `build_macos_dmg.sh` and `build_linux.sh`, install third-party `[db]` drivers as prebuilt wheels (`--only-binary=:all:`) without `--no-build-isolation` (prevents `cryptography` sdist/`maturin` build failures on macOS `x86_64`), and keep `packaging/render_manual_pdf.py` running headless Chrome/Edge under `arch -arm64` whenever `sysctl.proc_translated == 1` (prevents Rosetta 2 headless PDF hangs). The `build-linux` job must keep building with uv's portable Python (the runner's own Python would raise the minimum glibc above 2.34) and testing the packaged app in clean containers against live PostgreSQL 15 and MySQL 8.0 (`packaging/smoke_test_databases.sh`).
- **macOS runner retry:** `build-macos` in `build-binaries.yml` uses `macos-26`, and `macos-15` on every second attempt, so a re-run never waits for the same pool. `macos-runner-recovery.yml` must retry a release with `gh run rerun --failed` on the same run, never by starting a second one, and only while its commit is still the head of `main`. Never use `macos-latest` for releases: it moves to a new macOS without notice, and the Intel package needs Rosetta 2. Runs of `ci-macos.yml` on `main` must never cancel each other.
- **Database password lookup:** The order is defined only in `db_password_variable_names()` (`runtime_config.py`): a custom `storage.password_env`, then `ROLLBACK_CONTROL_DB_PASSWORD_<MYSQL|POSTGRESQL>`, then the shared `ROLLBACK_CONTROL_DB_PASSWORD`, then `MYSQL_PWD` / `PGPASSWORD`; each name is checked in the OS environment before the workspace `.env`, and a database never reads the other one's variables. Passwords are never written to `runtime.json`, `.env`, logs, traces or `os.environ`; the interactive menu keeps a verified password in session memory only and never uses a stored one without asking (`[PASSWORD FOUND]` → `[1]` / `[2]`). Tests that touch password lookup must clear every variable in `_DB_ENV_VARS` (`tests/test_dynamic_runtime_workspace.py`); add new variables there. The Windows restart hint (`password_variable_restart_hint()`) reads the registry, so that test module stubs `_saved_windows_variable_names` in `setUp`; keep any new prompt tests machine-independent the same way.
- **Trace storage with a database:** For PostgreSQL / MySQL the menu `[9]` wizard offers only `auto` (database) and `both` (database + disk); `disk` stays valid in `runtime.json` / `--trace-sink` but `doctor` and `validate-config` print an advisory `[WARN] Trace Storage` line (exit code unchanged). `trace_sink: "db"` with in-memory storage is rejected fail-closed.
- **Saved connections & reset:** `storage` is the only active connection; `saved_connections` is an optional list in `runtime.json` (PostgreSQL / MySQL only, `_CONNECTION_KEYS`, never a password), absent from the default files. Connections are identified by backend, host, port, database and username. `password_env` and `ssl_ca` must never carry over between a MySQL and a PostgreSQL connection. Menu `[9]` tests the candidate from `preview_runtime_storage_settings()` (which ignores environment overrides) and writes only afterwards; menu `[R]` (`reset_runtime_settings()`) validates the defaults from a temporary file, writes `<name>.bak` (gitignored), then replaces the file.
- **One database per workspace:** `workspace_database.py` records the first persistent database in `rollback_control.database.json` (gitignored, never a username or password). Any new command that writes to a configured database must call `check_database()` before its first write, and `record_first_database()` only after the database was reached. Only a confirmed switch in menu `[9]` may call `replace_recorded_database()`. An unreadable record must stop runs, and read-only commands (`traces`, `doctor`) must not be blocked. Runs of all three engines must label their traces with the real backend and return `created_at_utc` in UTC.
- **Local database settings:** Keep personal PostgreSQL / MySQL settings in the gitignored `runtime.local.json` (`personal_runtime_file()`): in a source checkout it is discovered before `runtime.json`, and menu `[9]` creates and writes it through `save_personal_storage_settings()`, never the tracked file. Packaged apps and external workspaces keep using their own `runtime.json`. The committed repo-root `runtime.json` must equal `standard_runtime_settings()`; CI enforces it with `packaging/check_runtime_defaults.py`, and `--fix` regenerates it after a change to `src/rollback_control/defaults/runtime.json`.
- **Test isolation:** `tests/isolation.py` runs every test in an empty temporary folder without database variables, so no test can reach a developer's database. Add new variables that select a database or supply its password to `DEVELOPER_VARIABLES`, and locate repository files from `__file__`, not the current folder. The only exception is `tests/live_database_checks.py`, which a developer starts by hand.
- **No live database tests in CI:** Never run tests against a real PostgreSQL or MySQL server in a CI workflow. They depend on a running server, credentials and timing, so they can break the pipeline for reasons unrelated to the change. CI tests must use in-memory or temporary-file SQLite and the emulated PostgreSQL / MySQL connections in `tests/test_multi_db_storage_and_traces.py`. Never call `tests/live_database_checks.py` from a workflow, and keep its name outside `test_*.py` so that pytest, `run_tests.py` and CI never collect it. Run it by hand on a local development server after changing storage, locking or refund rules. The one exception is the existing packaging check in the release build (`build-linux` in `build-binaries.yml`), which runs `packaging/smoke_test_databases.sh` on the packaged app with disposable database containers; it is not part of pull request CI and must not be copied into `ci.yml` or `ci-macos.yml`.
