# Running Scenarios, Interactive Console & Dynamic Workspaces (`rollback_control`)

This guide is the operational reference for `rollback_control`: first-time installation, the zero-argument **Interactive Console Menu (`[1–8, Q]`)**, dynamic organization workspaces (`init`, `validate-config`, `runtime.json`), declarative playbooks (`S05`), CLI flags, `src/rollback_control/defaults/configs/*.json` field schemas, output artifact paths, experiment recipes, and running the verification and test suites.

> **Architecture, Formal Contracts & Scenario Walkthroughs:** For the end-to-end architecture diagram, formal Gate 1/Gate 2 contracts, step-by-step walkthroughs of all four scenarios (`S01`, `S02`, `S14`, `S24`), programmatic configuration, and production runbooks, see the [User Manual](USER_MANUAL.md).

---

## 1. First-Time Setup & Health Check

`rollback_control` requires **Python 3.12+** (tested on 3.12–3.15) and has **zero runtime dependencies** (it uses only the Python standard library and a self-contained PEP 517/660 `backend.py`).

Commands that reference local repository files (`src\rollback_control\defaults\configs\...`, `examples\...`, `tests\...`) should be run from the repository root (`rollback-control/`) or with explicit file paths. Once installed (editable or wheel) — or packaged as a standalone Windows `.exe` / macOS `.app` binary via `packaging/entry.py` — the `rollback-control` CLI (`init`, `validate-config`, `doctor`, `demo`, `run`, `verify`, `benchmark`, and the zero-argument interactive console) works from **any working directory**, including an empty folder outside the repository.

### First-Time Installation (Editable Mode)

**Windows PowerShell:**
```powershell
# 1. Create a virtual environment
python -m venv .venv

# 2. Activate the virtual environment
.\.venv\Scripts\Activate.ps1

# 3. Install rollback_control in editable mode (registers the package and `rollback-control` CLI)
pip install -e .

#    Offline alternative (no internet required because backend.py has zero build dependencies):
#    pip install --no-build-isolation -e .

# 4. (Optional) Install dev tools for pytest, mypy, and ruff checks
#    (backend.py is a minimal stdlib backend and does not export pyproject extras)
pip install pytest mypy ruff
```

**macOS / Linux (bash/zsh):**
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
# Optional dev tools:
# pip install pytest mypy ruff
```

### Returning Sessions & Health Check

Once installed, activate `.venv` (or invoke `.venv\Scripts\python.exe` directly on Windows) and verify the installation:

```powershell
# Activate virtual environment (Windows PowerShell)
.\.venv\Scripts\Activate.ps1

# Check installed package version
python -m rollback_control --version

# Verify environment, SQLite storage, and capability manifests
python -m rollback_control doctor
# Equivalent console entrypoint registered by `pip install -e .`
# (if Windows Application Control blocks `.venv\Scripts\*.exe` shims, use `python -m ...`):
rollback-control doctor
```

> **Windows Console Note:** `rollback_control.cli` automatically reconfigures `stdout`/`stderr` to UTF-8 on Windows consoles (`_ensure_utf8_streams()`), so Unicode status symbols (`✓`, `✗`, `⏳`) render cleanly out of the box without manually setting `$env:PYTHONIOENCODING = "utf-8"`.

---

## 2. Interactive Console Menu (Zero-Argument Launcher)

Running `rollback-control` (or `python -m rollback_control`, or double-clicking a packaged Windows `.exe` / macOS `.app` built from `packaging/entry.py`) with **zero arguments** in an interactive terminal opens the guided console menu:

```text
================================================================================
ROLLBACK_CONTROL INTERACTIVE CONSOLE — v0.1.0a1
================================================================================
[WORKSPACE] Mode: Bundled Defaults (src/rollback_control/defaults) | Output: runs
--------------------------------------------------------------------------------
  [1] Initialize Custom External Workspace Directory (init)
  [2] Run System Health & Config Check (doctor + validate-config)
  [3] Run Scenario S01 (Marketplace Refund Timeout & Dispute Overlap)
  [4] Run Scenario S02 (Resource Reassignment Handoff)
  [5] Run Scenario S14 (Conditional Compensation & Retained Obligation)
  [6] Run Scenario S24 (Stale Queued Message Invalidation)
  [7] Run Custom Organization Playbook (S05)
  [8] Run Full Verification & Ablation Suite (verify --suite all)
  [Q] Quit
================================================================================
Select an action [1-8 or Q]:
```

### Interactive Menu Flow & Safety Behavior

```mermaid
flowchart TD
    START["Launch 'rollback-control' (zero args, interactive TTY)"] --> DISC["Discover Active Workspace (CWD -> exe_dir -> persisted pointer -> Bundled Defaults)"]
    DISC -- "Valid bundle or defaults" --> MENU["Display Interactive Console Menu [1-8 or Q]"]
    DISC -- "WorkspaceConfigError" --> ERR["Print Actionable 4-Layer Error Report & Open Menu"]
    ERR --> MENU

    MENU -- "[1] init" --> PATH["Prompt Target Folder (strips Explorer/Finder quotes & macOS escaped spaces)"]
    PATH --> EXISTS{"Existing input/, output/ or runtime.json?"}
    EXISTS -- "Yes" --> WARN["Warn & Prompt Case-Insensitive (y/n)"]
    WARN -- "n / no" --> KEEP["Preserve Existing Workspace & Keep Active Pointer"] --> MENU
    WARN -- "y / yes" --> RESET["Clean Reset & Export Default input/ + output/ + runtime.json"] --> RELOAD1["Reload & Track Active Workspace"] --> MENU
    EXISTS -- "No" --> RESET

    MENU -- "[2-8]" --> BOOT{"In Bundled Defaults Mode?"}
    BOOT -- "Yes" --> AUTOBOOT["Auto-Bootstrap Default Workspace (input/, output/, runtime.json)"] --> EXEC
    BOOT -- "No" --> RELOAD2["Live-Reload & 4-Layer Validate Workspace JSON Edits"]
    RELOAD2 -- "Validation Error" --> FIX["Print Error Report (0 State Written) & Return to Menu"] --> MENU
    RELOAD2 -- "Valid" --> EXEC["Execute Selected Action: [2] validate+doctor | [3-6] S01/S02/S14/S24 | [7] S05 Playbook | [8] verify --suite all"]
    EXEC --> MENU

    MENU -- "[Q]" --> EXIT["Exit Cleanly (code 0)"]
```

Key interactive behaviors implemented in `src/rollback_control/cli.py` and `src/rollback_control/runtime_config.py`:
- **Cross-platform path input (`[1]`):** Pasting or dragging a folder from Windows Explorer ("Copy as path") or macOS Finder automatically strips surrounding quotes (`'...'` / `"..."`) and unescapes POSIX `\ ` spaces.
- **Safe overwrite protection:** If `input/`, `output/`, or `runtime.json` already exists at the target path, the menu displays a `[WARNING]` banner and prompts `Do you want to continue? (y/n):` (case-insensitive). Answering `n` preserves all edits and output history.
- **Live config reload before every action (`[2]`–`[8]`):** You can edit any JSON file inside `input/` in another editor while the console stays open; selecting `[2]`–`[8]` immediately reloads and 4-layer validates your edits before executing.
- **Automatic workspace persistence:** Once initialized, the active workspace pointer is remembered across future sessions (in `<venv>/.rollback_control_workspace.json`, OS user config dir such as `%LOCALAPPDATA%\rollback_control\active_workspace.json` or `~/Library/Application Support/rollback_control/active_workspace.json`, or `<exe_dir>/runtime.json` for standalone binaries).
- **Graceful error recovery:** If an edited JSON file has syntax or schema errors at startup, zero-arg interactive mode still opens the menu, prints the exact file/line/field fix instructions, and lets you fix the file or select `[1]` to re-initialize.

---

## 3. Dynamic Organization Workspaces (`init`, `validate-config` & `runtime.json`)

For external evaluation, custom policies, or standalone binary deployment, initialize an editable workspace outside the package directory:

```powershell
# Initialize a new external workspace with editable input/ and output/ folders
rollback-control init --dir D:\org_workspace\input --out-dir D:\org_workspace\output

# Restore only missing default files without overwriting your custom edits
rollback-control init --dir D:\org_workspace\input --out-dir D:\org_workspace\output --repair

# Non-interactively reset all workspace files back to factory defaults (skips y/n prompt)
rollback-control init --dir D:\org_workspace\input --out-dir D:\org_workspace\output --force

# Validate runtime.json and every JSON file in input/ across all 4 fail-closed layers
rollback-control validate-config

# Target a specific workspace explicitly from anywhere
rollback-control --runtime D:\org_workspace\runtime.json validate-config
rollback-control --runtime D:\org_workspace\runtime.json doctor
```

### 4-Tier Configuration Discovery Order

`load_runtime_bundle()` resolves configuration deterministically in strict precedence order:
1. **Explicit CLI flags** (`--config`, `--db`, `--out`) override workspace paths for that invocation.
2. **Explicit `--runtime <path/to/runtime.json>`** loads the specified workspace.
3. **Active Workspace Discovery** checks `./runtime.json` (or `./input/runtime.json`), then the standalone binary host directory (`exe_dir`, unwrapping macOS `.app/Contents/MacOS` so files sit beside the `.app`), then the persisted active-workspace pointer. (Frozen standalone executables auto-bootstrap a default workspace on first run, falling back to `~/rollback_control_workspace` if the binary folder is read-only.)
4. **Bundled Defaults (`rollback_control.defaults`)** when no workspace is initialized (Developer / Library / empty-directory wheel mode, writing outputs to `runs/`).

### Workspace Directory Layout & `runtime.json`

Running `rollback-control init` exports all 13 canonical default JSON files into 5 editable folders alongside `runtime.json` and `output/`:

```text
<workspace_root>/
├── runtime.json                  # Paths, scenario_configs map, engine flags & default_action
├── input/
│   ├── configs/                  # s01_dispute_overlap.json, s01_with_issuer_posting.json, s02_reassignment.json, s14_compensation.json, s24_stale_invalidation.json
│   ├── policies/                 # default_policy.json (policy_revision, repair routes & template bindings)
│   ├── templates/                # approved_templates.json (anti-smuggling constrained notification schemas)
│   ├── manifests/                # provider_manifests.json (6 provider capability & freshness contracts)
│   └── workflows/                # s01_workflow.json, s02_workflow.json, s14_workflow.json, s24_workflow.json, s05_custom_playbook.json
└── output/                       # Per-run timestamped trace & config snapshot directories
```

In `runtime.json`:
- `paths`: `configs_dir`, `policies_dir`, `templates_dir`, `manifests_dir`, `workflows_dir`, `output_dir`, and `db_path` (default `":memory:"`, or a persistent SQLite path such as `"./output/audit.db"`).
- `scenario_configs`: maps `S01`, `S02`, `S14`, `S24` to default filenames inside `configs_dir`.
- `engine`: `strict_manifest_freshness` (`true`), `require_initialized_exposure` (`true`), `max_cache_entries` (`1024`), `max_event_log_entries` (`2048`).
- `default_action`: controls zero-argument launch behavior (`"interactive_or_help"` by default, or `"demo"`, `"verify"`, `"doctor"`).

### 4-Layer Fail-Closed Validation (`validate-config`)

Before any scenario or workflow executes against a workspace, `runtime_config.py` validates every file and aborts with zero state changes (exit code `2`) if any issue is found:
- **Layer 1 (Structure & Presence):** Verifies all 5 `input/` directories exist, contain `.json` files, and include all mapped `scenario_configs`.
- **Layer 2 (Syntax & Secret Hygiene):** Parses UTF-8/UTF-8-BOM JSON with exact line/column error reporting and rejects plaintext secret/credential keys (`secret`, `private_key`, `password`, `api_key`, `access_token`) inside config files.
- **Layer 3 (Schema & Anti-Smuggling):** Enforces typed scenario config schemas, provider manifest contracts, and notification template rules (forbidding completion wording inside pending templates).
- **Layer 4 (Cross-File Integrity & DAG Safety):** Verifies that policies and workflows reference valid template IDs, registered participants/verifiers, valid playbook actions, and cycle-free workflow DAGs (3-color DFS), then computes a content-addressed SHA-256 provenance digest (`config_digest`).

---

## 4. Where to Provide Inputs (`configs/` & `input/`)

Canonical scenario inputs live in `src/rollback_control/defaults/configs/` (or `<workspace>/input/configs/` after running `rollback-control init`). You can pass either an explicit path or a bare filename inside the active `configs_dir` to `--config` (for example, `--config s01_with_issuer_posting.json` or `--config my_custom_s01.json`).

- **Comment keys:** Any top-level key starting with `_` (such as `"_description"`) is ignored automatically.
- **Encoding:** UTF-8 files with or without a BOM (`utf-8-sig`) are supported (safe for Windows editors and PowerShell).
- **Strict boundary validation:**
  - Unknown field names are rejected immediately.
  - Integer fields reject booleans, floats, and strings; numeric timing fields (`remaining_delay_bound_sec`, `safety_margin_sec`, `clock_drift_rho`) reject booleans and strings.
  - Identifier fields embedded in constrained templates (`payment_id`, `currency`, `dispute_id`, `host_id`, `assigned_owner`, `accountable_owner`) must match `^[A-Za-z0-9_.:@-]{1,64}$` and cannot contain completion wording (such as `completed`, `done`, or `resolved`).
  - Timeline ordering and deadline bounds (`token_expiry`, `witness_valid_until`) are validated before execution begins.
  - CLI validation and runtime errors are printed to `stderr` with exit code `1`.
- **Defaults:** Omitting `--config` runs each scenario with its built-in Patent R7 defaults.

### Available Input Files

| Config File | Scenario | Patent Claims Exercised |
|---|---|---|
| `src/rollback_control/defaults/configs/s01_dispute_overlap.json` | **S01** — Refund Timeout & Bank Dispute Overlap (`$400 USD`, customer-credit stays `OPEN`, post-posting completion **BLOCKED**, mock recipient deliveries: `1`) | Claims 1, 7, 10, 11, 14, 20 (FIG. 8) |
| `src/rollback_control/defaults/configs/s01_with_issuer_posting.json` | **S01 Variant** — Custom `EUR 750` payment with optional `FINAL` issuer-posting route (`840`/`841`) enabled (`PAYMENT_REFUND_OBLIGATION=RESOLVED`, post-posting completion **DELIVERED**, mock recipient deliveries: `2`, while `DISPUTE_MUTUAL_EXCLUSION` stays `ACTIVE` blocking further credit actions) | Claim 14 optional posting verifier (FIG. 8 `831`/`840`/`860`) |
| `src/rollback_control/defaults/configs/s02_reassignment.json` | **S02** — Resource Reassignment Accountable Handoff Without False Completion (3 resources in config) | Claims 1–4, 8, 13, 15, 16, 19 (FIGS. 2 & 6) |
| `src/rollback_control/defaults/configs/s14_compensation.json` | **S14** — Conditional Compensation (`If-Match` 412) & Retained Conflict Obligation | Claims 1, 12, 15, 16, 19 (FIG. 5) |
| `src/rollback_control/defaults/configs/s24_stale_invalidation.json` | **S24** — Stale Queued Message Invalidation Before Gate 2 Dispatch | Claims 1(g), 6, 8, 13, 18 (FIG. 7) |
| `src/rollback_control/defaults/workflows/s05_custom_playbook.json` | **S05** — Declarative Organization Playbook (refund timeout + dispute + blocked early completion + escalation ticket + `FINAL` issuer posting) | End-to-end declarative Gate 1/2 & `playbook_runner.py` |

---

## 5. Running Scenarios & Custom Playbooks Dynamically via CLI

```powershell
# S01: Marketplace Refund Timeout & Bank Dispute Overlap ($400 USD: obligation OPEN, completion BLOCKED, recipient deliveries=1)
python -m rollback_control demo --scenario S01 --mode mock --config src\rollback_control\defaults\configs\s01_dispute_overlap.json

# S01 Variant: Custom EUR 750 with verified FINAL issuer posting (obligation RESOLVED, completion DELIVERED, recipient deliveries=2; saved in its own run folder without overwriting $400)
python -m rollback_control demo --scenario S01 --mode mock --config src\rollback_control\defaults\configs\s01_with_issuer_posting.json

# S02: Resource Reassignment Handoff (partial-witness check, work-item handoff, verified completion)
python -m rollback_control demo --scenario S02 --mode mock --config src\rollback_control\defaults\configs\s02_reassignment.json

# S14: Conditional Compensation (If-Match 412 conflict, retained obligation, scoped status notice)
python -m rollback_control demo --scenario S14 --mode mock --config src\rollback_control\defaults\configs\s14_compensation.json

# S24: Stale Queued Message Invalidation (verified manual recovery -> Gate 2 STALE_BLOCKED)
python -m rollback_control demo --scenario S24 --mode mock --config src\rollback_control\defaults\configs\s24_stale_invalidation.json

# S05: Declarative Organization Playbook (runs input/workflows/s05_custom_playbook.json with zero Python code)
python -m rollback_control run --workflow S05 --mode mock
# Equivalent via `demo`:
python -m rollback_control demo --scenario S05 --mode mock
```

### Global & Subcommand CLI Flags (`demo` / `run`)

| Flag | Default | Purpose |
|---|---|---|
| `--runtime` *(global, before subcommand)* | `None` | Explicit path to `runtime.json` targeting a specific organization workspace |
| `--scenario` *(on `demo`)* / `--workflow` *(on `run`)* | *(required)* | Case-insensitive: `S01` (`DISPUTE_OVERLAP`, `SCENARIO_1`), `S02` (`REASSIGNMENT`, `SCENARIO_2`), `S14` (`SCENARIO_14`), `S24` (`SCENARIO_24`), `S05`, or any custom `workflow_id` / filename stem in `input/workflows/` |
| `--mode` | `mock` | Execution mode (`mock` runs fully offline with zero external credentials) |
| `--config` | `None` | Path or bare filename (resolved against CWD first, then active `configs_dir`) of a JSON input configuration |
| `--db` | `:memory:` (or `runtime.json` `paths.db_path`) | Persist the SQLite ledger to a file on disk (e.g., `--db runs\s14.db`). Parent directories are created automatically. Rerunning against the same DB safely advances `execution_id` (`<id>_run2`, `<id>_run3`, ...) so all 17 audit tables (`registry_state`, `executions`, `obligations`, `compiled_plans`, `edge_satisfaction_links`, `inverse_plans`, `effect_evidence`, `outbox`, `consumed_tokens`, `credit_exposure_ledger`, `processor_refund_confirmations`, `dispute_exposure_estimates`, `evidence_lots`, `lot_allocations`, `event_log`, `verifier_watermarks`, `trust_keys`) plus 2 immutability triggers (`outbox_immutable_request`, `inverse_plans_immutable`) retain full history without key collisions (matching PostgreSQL 15+ DDL in `src/rollback_control/storage/schema.py`) |
| `--out` | `output/` (workspace) or `runs/` (bundled defaults) | Base output directory (also supported on `verify` and `benchmark`); each scenario `demo` / `run` writes to its own distinct subdirectory (`<scenario>_<exec_id>_<ts>_<id>/`) containing `config.json` and the trace JSON with provenance so earlier runs are never overwritten |

### Authoring Custom Declarative Playbooks (`input/workflows/*.json`)

You can copy `input/workflows/s05_custom_playbook.json` (set `"mode": "playbook"` and a unique `"workflow_id"`) to model custom multi-step recovery workflows without writing Python code. `playbook_runner.py` compiles the workflow DAG, validates policies/templates, and executes `execution_steps` sequentially through `CoordinatorLedger`, `EvidenceVerifierRegistry`, and `CredentialHoldingGateway` using 9 supported actions:
- `seed_payment`, `seed_host_account`
- `dispatch_refund`, `inject_dispute`
- `qualify_work_item_repair`, `dispatch_pending_notice`
- `submit_issuer_posting`, `attempt_completion_notice`, `dispatch_completion_notice`

You can also add extra successor steps directly into `input/workflows/s01_workflow.json`–`s24_workflow.json`; built-in scenarios automatically compile and execute extra successors through Gate 1, Outbox, Gate 2, and `CredentialHoldingGateway`.

Example saving both the trace JSON and SQLite database to `runs\`:

```powershell
python -m rollback_control demo --scenario S14 --mode mock --config src\rollback_control\defaults\configs\s14_compensation.json --db runs\s14.db --out runs
```

---

## 6. Input Configuration Field Reference

All typed schemas and validators live in `src/rollback_control/scenarios/config.py`.

### S01 (`S01DisputeConfig`)

| Field | Default | Description & Constraints |
|---|---|---|
| `tenant_id`, `execution_id`, `db_path` | `"tenant_mkt"`, `"exec_pay_01"`, `":memory:"` | Execution scope and SQLite path (non-empty strings) |
| `payment_id`, `currency`, `destination_scope` | `"pay_tx_901"`, `"USD"`, `"cardholder_acct_901"` | Payment & cardholder destination scope (`payment_id`, `currency` must be safe identifiers) |
| `original_amount`, `refund_amount`, `max_allowable_credit` | `400`, `400`, `400` | Positive integers; `refund_amount <= max_allowable_credit` (partial refunds supported) |
| `dispute_id`, `dispute_amount` | `"disp_chrg_888"`, `400` | Bank chargeback/dispute safe identifier and positive integer amount |
| `idempotency_key`, `idempotency_retention_sec`, `refund_occurrence_id` | `"idemp_ref_101"`, `60`, `"occ_refund_901"` | Deduplication key, retention horizon (`>= 1` sec, enforced by both simulator and coordinator), and logical occurrence ID |
| `dispatch_time`, `timeout_time`, `dispute_time`, `restart_time`, `retry_check_time`, `reconciliation_time` | `1`, `10`, `50`, `55`, `58`, `65` | Non-negative integers satisfying `dispatch_time <= timeout_time <= dispute_time <= restart_time <= retry_check_time <= reconciliation_time` |
| `remaining_delay_bound_sec`, `safety_margin_sec`, `clock_drift_rho` | `5.0`, `1.0`, `0.0001` | Claim 11 retry acceptance interval parameters (`B >= 0`, `M >= 0`, `0 <= rho < 1`) |
| `include_final_issuer_posting`, `issuer_posting_time`, `issuer_posting_finality` | `false`, `75`, `"FINAL"` | Enable optional FIG. 8 `840`/`841` posting route (`issuer_posting_time >= reconciliation_time` when enabled); `"FINAL"` verifies against `refund_amount`, resolves `PAYMENT_REFUND_OBLIGATION`, and unlocks the post-posting completion notice (`mock_recipient_delivery_count=2`, while `DISPUTE_MUTUAL_EXCLUSION` stays `ACTIVE` blocking further credit); `"PROVISIONAL"` or `false` keeps it `OPEN` and blocks completion (`mock_recipient_delivery_count=1`) |
| `witness_valid_until`, `token_expiry` | `120`, `120` | Positive integers, both strictly `> retry_check_time` |
| `trace_reference_value`, `assigned_owner`, `recipient` | `"arn_74928100421"`, `"payments_ops_q2"`, `"customer@example.com"` | Trace reference (ARN), safe-identifier ops owner, and notification recipient |

### S02 (`S02ReassignmentConfig`)

| Field | Default | Description & Constraints |
|---|---|---|
| `tenant_id`, `execution_id`, `db_path` | `"tenant_ent"`, `"exec_reassignment_01"`, `":memory:"` | Execution scope and SQLite path (non-empty strings) |
| `resources` | `["res_srv_01", "res_srv_02"]` | Non-empty list of non-empty resource IDs bound by `ALL_SUBJECTS_MATCH` (`src/rollback_control/defaults/configs/s02_reassignment.json` uses 3 resources) |
| `destination_owner`, `accountable_owner`, `issue_ref` | `"dest_owner_q7"`, `"q7_owner"`, `"reassignment_failure_srv"` | Target resource owner, safe-identifier work-item owner, and work-item issue reference |
| `repair_time`, `dispatch_time`, `resolution_time` | `10`, `15`, `30` | Non-negative integers; `dispatch_time >= repair_time`, and `resolution_time >= dispatch_time` when `include_reassignment_resolution` is `true` |
| `witness_valid_until`, `token_expiry` | `90`, `95` | Positive integers, both strictly `> dispatch_time` (outbox deadline capped to `min(token_expiry, witness_valid_until)`) |
| `recipient` | `"ops_lead@example.com"` | Notification recipient address |
| `include_reassignment_resolution` | `true` | If `true`, verifies native-fence tombstone resolution & sends completion notice; if `false`, leaves obligation `OPEN` |

### S14 (`S14CompensationConfig`)

| Field | Default | Description & Constraints |
|---|---|---|
| `tenant_id`, `execution_id`, `db_path` | `"tenant_mkt"`, `"exec_s14_host_02"`, `":memory:"` | Execution scope and SQLite path (non-empty strings) |
| `host_id`, `initial_version`, `initial_balance` | `"host_acc_42"`, `7`, `1000` | Safe-identifier host account ID, initial version (`>= 1`), and integer starting balance |
| `forward_delta`, `intervening_delta` | `150`, `-50` | Non-zero integer deltas for forward adjustment (`initial_version -> +1`) and concurrent update (`+1 -> +2`) triggering `412` |
| `forward_time`, `intervening_time`, `compensation_time`, `repair_time`, `dispatch_time` | `1`, `20`, `30`, `35`, `40` | Non-negative integers satisfying `forward_time <= intervening_time <= compensation_time <= repair_time <= dispatch_time` |
| `assigned_owner`, `recipient` | `"billing_ops_q7"`, `"host_owner@example.com"` | Safe-identifier work-item owner and notification recipient |
| `witness_valid_until`, `token_expiry` | `100`, `100` | Positive integers, both strictly `> dispatch_time` |

### S24 (`S24InvalidationConfig`)

| Field | Default | Description & Constraints |
|---|---|---|
| `tenant_id`, `execution_id`, `db_path` | `"tenant_mkt"`, `"exec_s24_host_02"`, `":memory:"` | Execution scope and SQLite path (non-empty strings) |
| `host_id`, `conflict_version`, `conflict_balance` | `"host_acc_42"`, `9`, `1100` | Safe-identifier host account ID, starting conflicted version (`>= 1`), and integer balance |
| `manual_recovery_delta` | `-150` | Non-zero integer recovery adjustment applied before the delayed Gate 2 claim |
| `qualification_time`, `queue_time`, `recovery_time`, `claim_time` | `35`, `40`, `45`, `50` | Non-negative integers satisfying `qualification_time <= queue_time < recovery_time <= claim_time` |
| `assigned_owner` | `"billing_ops_q7"` | Safe-identifier work-item owner |
| `witness_valid_until`, `token_expiry` | `100`, `100` | Positive integers, both strictly `> queue_time` |

---

## 7. Where Outputs Are Generated (`output/` or `runs/`)

By default, every scenario `demo` or `run` command writes its artifacts into a **distinct per-run subdirectory** under `<workspace>/output/` (when an initialized workspace is active), `runs/` (in bundled-defaults mode), or the directory passed to `--out`, formatted as `<scenario>_<execution_id>_<UTC_timestamp>_<short_id>/`, so consecutive runs with different configs never overwrite earlier evidence. Each scenario run folder saves:
- **`config.json`** — only the pure resolved scenario input parameters (no git or run metadata), cleanly diffable against `src/rollback_control/defaults/configs/*.json` and directly replayable via `--config <run_dir>\config.json`.
- **`<scenario>_trace.json`** (or **`<workflow_id>_playbook_trace.json`** for declarative playbooks) — the scenario output evidence together with `run_id`, `run_dir`, `config_path`, `trace_path`, `config`, and `provenance` (`run_id`, `timestamp_utc`, `package_version`, `commit`, `commit_source`, `config_source`, `config_sha256` / `runtime_config_digest`).

Commit provenance never invokes the `git` CLI at runtime: local source checkouts read `.git/HEAD` directly in pure Python (`commit_source: "source_head"`), source ZIPs / unpacked sdists with `pyproject.toml` but no `.git` report `commit: null` (`commit_source: "unavailable"`) without falling through to unrelated installed wheels, and installed wheels read static build metadata (`build_provenance.json` stamped at build time — optionally overridden via `ROLLBACK_CONTROL_BUILD_COMMIT` in CI/Docker builds without `.git` — returning `commit_source: "wheel_metadata"` cleanly in data centers with no `git` installed). Scenario JSON files are written atomically (`mkstemp` + `fsync` + `os.replace`); if `--out` is not writable (`PermissionError`), output falls back to the OS temporary directory and prints the exact file paths in the summary.

| Command | Generated Output Path (under `<output_dir>`, i.e. `output/` or `runs/`) |
|---|---|
| `demo --scenario S01` | `s01_<exec_id>_<ts>_<id>/dispute_overlap_trace.json` + `config.json` |
| `demo --scenario S02` | `s02_<exec_id>_<ts>_<id>/s02_reassignment_trace.json` + `config.json` |
| `demo --scenario S14` | `s14_<exec_id>_<ts>_<id>/s14_trace.json` + `config.json` |
| `demo --scenario S24` | `s24_<exec_id>_<ts>_<id>/s24_trace.json` + `config.json` |
| `run --workflow S05` / `demo --scenario S05` | `s05_<exec_id>_<ts>_<id>/s05_playbook_trace.json` + `config.json` |
| `verify --suite acceptance` | `acceptance_verification.json` (plus `ablation_results.json` and per-run S01/S14/S24 trace folders) |
| `verify --suite ablations` | `ablation_results.json` |
| `verify --suite benchmarks` / `benchmark` | `baseline_comparison.json` |

---

## 8. Quick Experiment Ideas

1. **Test Claim 14 `PROVISIONAL` vs. `FINAL` Issuer Posting (and Partial Refunds):**
   Copy `src\rollback_control\defaults\configs\s01_with_issuer_posting.json`, change `"issuer_posting_finality"` from `"FINAL"` to `"PROVISIONAL"`, and re-run S01 — the coordinator rejects the provisional posting, keeps `Customer-Credit Obligation: OPEN`, and blocks the post-posting completion notice (`Mock Recipient Deliveries: 1` vs. `2` for `FINAL`, while preserving both run folders under `runs/`). You can also test a partial refund (e.g., `"original_amount": 400`, `"max_allowable_credit": 400`, `"refund_amount": 200`, `"dispute_amount": 200`, `"issuer_posting_finality": "FINAL"`) to verify it resolves cleanly against `refund_amount`.
2. **Test Claim 11 Custom Retention Horizon (`idempotency_retention_sec`):**
   In a copy of `src\rollback_control\defaults\configs\s01_dispute_overlap.json`, lower `"idempotency_retention_sec"` to `20` and set `"dispute_time": 25`, `"restart_time": 30`, `"retry_check_time": 35`, `"reconciliation_time": 40`. Both the simulator and coordinator enforce the `20s` horizon, blocking retry with `RETENTION_BOUNDARY_EXCEEDED`.
3. **Test Claim 12 Custom Host Balances:**
   In a copy of `src\rollback_control\defaults\configs\s14_compensation.json`, set `"initial_balance": 2000`, `"forward_delta": 300`, `"intervening_delta": -75`. The conditional inverse (`If-Match:8`) fails with `412`, preserving the `-$75` update at balance `$2225` (`v9`).
4. **Test Claim 2–4 Multi-Resource Handoff Without Resolution:**
   In a copy of `src\rollback_control\defaults\configs\s02_reassignment.json`, add more entries to `"resources"` and set `"include_reassignment_resolution": false` to observe partial-witness rejection, pending handoff dispatch, and `REASSIGNMENT_ORIGINAL_OBLIGATION` remaining `OPEN`.
5. **Test Dynamic Workspace Live-Reload & Custom Playbook (`S05`):**
   Run `rollback-control` (zero args), pick `[1]` to initialize an external workspace, edit `input/workflows/s05_custom_playbook.json` (for example, change the refund amount to `1200` EUR or change `finality` to `"PROVISIONAL"`), then select `[2]` to verify all 4 validation layers and `[7]` to execute the updated playbook live.

---

## 9. Running Verification Suites, Examples, Tests & Static Checks

```powershell
# Windows PowerShell: ensure UTF-8 output for verification checkmarks
$env:PYTHONIOENCODING = "utf-8"

# Run full automated verification (acceptance + 5 ablations + 5 baseline comparisons)
python -m rollback_control verify --suite all

# Or run individual verification suites / baseline comparison
python -m rollback_control verify --suite acceptance
python -m rollback_control verify --suite ablations
python -m rollback_control verify --suite benchmarks
python -m rollback_control benchmark

# Verify installed wheel from an empty directory outside the repository (5/5 acceptance checks, exit 0)
$wdir = Join-Path $env:TEMP "rc_wheel_check"
python -c "import backend; print(backend.build_wheel(r'$wdir\dist'))"
python -m venv "$wdir\venv"
& "$wdir\venv\Scripts\python.exe" -m pip install --no-index --no-deps "$wdir\dist\rollback_control-0.1.0a1-py3-none-any.whl"
New-Item -ItemType Directory -Force -Path "$wdir\empty" | Out-Null
Push-Location "$wdir\empty"
& "$wdir\venv\Scripts\python.exe" -m rollback_control verify --suite acceptance
# Equivalent console shim (use where Windows Application Control permits .exe shims in %TEMP%):
# & "$wdir\venv\Scripts\rollback-control.exe" verify --suite acceptance
Pop-Location
Remove-Item -Recurse -Force $wdir

# Run standalone example scripts
python examples\quickstart.py
python examples\s14_demo.py
python examples\s24_demo.py

# Run all 132 automated tests across all 18 modules with zero external test runners (pure stdlib unittest)
python tests\run_tests.py
python -m unittest discover -s tests -v

# Run individual unittest modules with verbose output
python -m unittest tests.test_acceptance_packaging -v
python -m unittest tests.test_config_scenarios -v
python -m unittest tests.test_durable_concurrency -v
python -m unittest tests.test_dynamic_runtime_workspace -v
python -m unittest tests.test_evidence_authority -v
python -m unittest tests.test_gateway_refund_outcomes -v
python -m unittest tests.test_identity_uncertainty -v
python -m unittest tests.test_money_reconciliation -v
python -m unittest tests.test_s14_s24_scenarios -v
python -m unittest tests.test_patent_claims_r7 -v
python -m unittest tests.test_patent_claims_r7_hardening -v
python -m unittest tests.test_patent_claims_r7_p1_p11 -v
python -m unittest tests.test_patent_r7_arch_audit_fixes -v
python -m unittest tests.test_phase1_production_hardening -v
python -m unittest tests.test_phase2_service_safety -v
python -m unittest tests.test_phase3_security_clock_registry -v
python -m unittest tests.test_phase4_observability -v
python -m unittest tests.test_phase5_architecture_dag_and_modularity -v

# Optional dev-tool checks (requires `pip install pytest mypy ruff`)
python -m pytest tests -v
python -m mypy src backend.py
python -m ruff check src tests backend.py
```
