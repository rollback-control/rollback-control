# Running Scenarios & Configuring Dynamic Inputs (`rollback_control`)

This guide explains how to run every scenario, verification suite, example, and unit test in `rollback_control`, where to provide custom JSON inputs, and where trace outputs and SQLite ledgers are written.

---

## 1. First-Time Setup & Health Check

`rollback_control` requires **Python 3.12+** (tested on 3.12–3.15) and has **zero runtime dependencies** (it uses only the Python standard library and a self-contained PEP 517/660 `backend.py`).

Run all commands from the repository root (`rollback-control/`).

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

# Verify environment, SQLite storage, and capability manifests
python -m rollback_control doctor
# Equivalent console entrypoint registered by `pip install -e .`
# (if Windows Application Control blocks `.venv\Scripts\*.exe` shims, use `python -m ...`):
rollback-control doctor
```

> **Windows Console Note:** Before running `verify --suite acceptance` or `verify --suite all` in a default Windows `cp1252` terminal, set `$env:PYTHONIOENCODING = "utf-8"` so Unicode status symbols (`✓`, `✗`, `⏳`) render without `UnicodeEncodeError`.

---

## 2. Where to Provide Inputs (`configs/`)

All scenario inputs are configured via JSON files in the `configs/` directory. You can edit any existing file or copy one (for example, `configs\my_custom_s01.json`) and pass it to the CLI with `--config`.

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
| `configs/s01_dispute_overlap.json` | **S01** — Refund Timeout & Bank Dispute Overlap (`$400 USD`, customer-credit stays `OPEN`) | Claims 1, 7, 10, 11, 14, 20 (FIG. 8) |
| `configs/s01_with_issuer_posting.json` | **S01 Variant** — Custom `EUR 750` payment with optional `FINAL` issuer-posting route (`840`/`841`) enabled | Claim 14 optional posting verifier |
| `configs/s02_reassignment.json` | **S02** — Resource Reassignment Accountable Handoff Without False Completion (3 resources in config) | Claims 1–4, 8, 13, 15, 16, 19 (FIGS. 2 & 6) |
| `configs/s14_compensation.json` | **S14** — Conditional Compensation (`If-Match` 412) & Retained Conflict Obligation | Claims 1, 12, 15, 16, 19 (FIG. 5) |
| `configs/s24_stale_invalidation.json` | **S24** — Stale Queued Message Invalidation Before Gate 2 Dispatch | Claims 1(g), 6, 8, 13, 18 (FIG. 7) |

---

## 3. Running Scenarios Dynamically via CLI

```powershell
# S01: Marketplace Refund Timeout & Bank Dispute Overlap (customer-credit stays OPEN)
python -m rollback_control demo --scenario S01 --mode mock --config configs\s01_dispute_overlap.json

# S01 Variant: Custom EUR 750 with verified FINAL issuer posting (resolves to RESOLVED)
python -m rollback_control demo --scenario S01 --mode mock --config configs\s01_with_issuer_posting.json

# S02: Resource Reassignment Handoff (partial-witness check, work-item handoff, verified completion)
python -m rollback_control demo --scenario S02 --mode mock --config configs\s02_reassignment.json

# S14: Conditional Compensation (If-Match 412 conflict, retained obligation, scoped status notice)
python -m rollback_control demo --scenario S14 --mode mock --config configs\s14_compensation.json

# S24: Stale Queued Message Invalidation (verified manual recovery -> Gate 2 STALE_BLOCKED)
python -m rollback_control demo --scenario S24 --mode mock --config configs\s24_stale_invalidation.json
```

### Optional CLI Flags on `demo`

| Flag | Default | Purpose |
|---|---|---|
| `--scenario` | *(required)* | Case-insensitive: `S01` (`DISPUTE_OVERLAP`, `SCENARIO_1`), `S02` (`REASSIGNMENT`, `SCENARIO_2`), `S14` (`SCENARIO_14`), or `S24` (`SCENARIO_24`) |
| `--mode` | `mock` | Execution mode (`mock` runs fully offline with zero external credentials) |
| `--config` | `None` | Path to a JSON input configuration file |
| `--db` | `:memory:` | Persist the SQLite ledger to a file on disk (e.g., `--db runs\s14.db`). Parent directories are created automatically. Rerunning against the same DB safely advances `execution_id` (`<id>_run2`, `<id>_run3`, ...) so all 13 audit tables (`registry_state`, `executions`, `obligations`, `compiled_plans`, `edge_satisfaction_links`, `outbox`, `consumed_tokens`, `credit_exposure_ledger`, `evidence_lots`, `lot_allocations`, `inverse_plans`, `effect_evidence`, `event_log`) retain full history without key collisions |
| `--out` | `runs` | Output directory for trace JSON artifacts |

Example saving both the trace JSON and SQLite database to `runs\`:

```powershell
python -m rollback_control demo --scenario S14 --mode mock --config configs\s14_compensation.json --db runs\s14.db --out runs
```

---

## 4. Input Configuration Field Reference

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
| `include_final_issuer_posting`, `issuer_posting_time`, `issuer_posting_finality` | `false`, `75`, `"FINAL"` | Enable optional FIG. 8 `840`/`841` posting route (`issuer_posting_time >= reconciliation_time` when enabled); `"FINAL"` verifies against `refund_amount` and resolves `PAYMENT_REFUND_OBLIGATION`, `"PROVISIONAL"` keeps it `OPEN` |
| `witness_valid_until`, `token_expiry` | `120`, `120` | Positive integers, both strictly `> retry_check_time` |
| `trace_reference_value`, `assigned_owner`, `recipient` | `"arn_74928100421"`, `"payments_ops_q2"`, `"customer@example.com"` | Trace reference (ARN), safe-identifier ops owner, and notification recipient |

### S02 (`S02ReassignmentConfig`)

| Field | Default | Description & Constraints |
|---|---|---|
| `tenant_id`, `execution_id`, `db_path` | `"tenant_ent"`, `"exec_reassignment_01"`, `":memory:"` | Execution scope and SQLite path (non-empty strings) |
| `resources` | `["res_srv_01", "res_srv_02"]` | Non-empty list of non-empty resource IDs bound by `ALL_SUBJECTS_MATCH` (`configs/s02_reassignment.json` uses 3 resources) |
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

## 5. Where Outputs Are Generated (`runs/`)

By default, every command writes JSON outputs into `runs/` (or the directory passed to `--out`). Scenario traces are written atomically; if the target `--out` directory is not writable (`PermissionError`), output falls back to the OS temporary directory and prints the exact file path in the summary.

| Command | Generated Output File |
|---|---|
| `demo --scenario S01` | `runs/dispute_overlap_trace.json` |
| `demo --scenario S02` | `runs/s02_reassignment_trace.json` |
| `demo --scenario S14` | `runs/s14_trace.json` |
| `demo --scenario S24` | `runs/s24_trace.json` |
| `verify --suite acceptance` | `runs/acceptance_verification.json` |
| `verify --suite ablations` | `runs/ablation_results.json` |
| `verify --suite benchmarks` / `benchmark` | `runs/baseline_comparison.json` |

---

## 6. Quick Experiment Ideas

1. **Test Claim 14 `PROVISIONAL` vs. `FINAL` Issuer Posting (and Partial Refunds):**
   Copy `configs\s01_with_issuer_posting.json`, change `"issuer_posting_finality"` from `"FINAL"` to `"PROVISIONAL"`, and re-run S01 — the coordinator rejects the provisional posting and keeps `Customer-Credit Obligation: OPEN`. You can also test a partial refund (e.g., `"original_amount": 400`, `"max_allowable_credit": 400`, `"refund_amount": 200`, `"dispute_amount": 200`, `"issuer_posting_finality": "FINAL"`) to verify it resolves cleanly against `refund_amount`.
2. **Test Claim 11 Custom Retention Horizon (`idempotency_retention_sec`):**
   In a copy of `configs\s01_dispute_overlap.json`, lower `"idempotency_retention_sec"` to `20` and set `"dispute_time": 25`, `"restart_time": 30`, `"retry_check_time": 35`, `"reconciliation_time": 40`. Both the simulator and coordinator enforce the `20s` horizon, blocking retry with `RETENTION_BOUNDARY_EXCEEDED`.
3. **Test Claim 12 Custom Host Balances:**
   In `configs\s14_compensation.json`, set `"initial_balance": 2000`, `"forward_delta": 300`, `"intervening_delta": -75`. The conditional inverse (`If-Match:8`) fails with `412`, preserving the `-$75` update at balance `$2225` (`v9`).
4. **Test Claim 2–4 Multi-Resource Handoff Without Resolution:**
   In `configs\s02_reassignment.json`, add more entries to `"resources"` and set `"include_reassignment_resolution": false` to observe partial-witness rejection, pending handoff dispatch, and `REASSIGNMENT_ORIGINAL_OBLIGATION` remaining `OPEN`.

---

## 7. Running Verification Suites, Examples, Tests & Static Checks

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

# Run standalone example scripts
python examples\quickstart.py
python examples\s14_demo.py
python examples\s24_demo.py

# Run all 67 unit tests (Claims 1–20, hardening M1–M12, remediation P1–P11, durable concurrency, evidence authority, dynamic config)
python tests\run_tests.py
python -m unittest discover -s tests -v

# Run individual test modules with verbose output
python -m unittest tests.test_patent_claims_r7 -v
python -m unittest tests.test_patent_claims_r7_hardening -v
python -m unittest tests.test_patent_claims_r7_p1_p11 -v
python -m unittest tests.test_config_scenarios -v
python -m unittest tests.test_durable_concurrency -v

# Optional dev-tool checks (requires `pip install pytest mypy ruff`)
python -m pytest tests -v
python -m mypy src
python -m ruff check --select F,E4,E7,E9 src tests
```
