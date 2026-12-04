# Reproducing the Research

This guide provides researchers, formal methods specialists, and peer reviewers with complete, deterministic reproduction procedures for the executable scenarios, invariant assertions, 5-factor ablations, baseline comparisons, and automated tests in `rollback_control`.

---

## 1. Experimental Environment & Determinism

All package scenarios, ablations, benchmarks, and unit tests execute deterministically using only the Python standard library:
- **Python Version:** Reference $\ge 3.12$ (tested across Python 3.12, 3.13, 3.14, and 3.15).
- **Zero Runtime Dependencies:** Pure standard-library execution (`sqlite3`, `hashlib`, `hmac`, `dataclasses`, `unittest`) prevents dependency drift across environments.
- **Determinism:** Core `rollback_control` scenarios, ablations, and baseline comparisons execute deterministically without stochastic RNG sampling. Standalone legacy root simulation scripts (`synthetic_simulation.py`, `deep_rollback_scenarios.py`, `generate_mathematical_model_dataset.py`) use fixed `SEED = 20261028`.

```bash
# Verify environment readiness, SQLite storage, and all 6 declared capability manifests
python -m rollback_control doctor
```

---

## 2. Executable Scenario Demonstrations (S01, S02, S14, S24)

All four executable CLI scenarios run offline in `--mode mock` with optional custom JSON inputs (`--config configs/*.json`) and optional file-backed SQLite persistence (`--db <path.db>`). See [Running Scenarios & Dynamic Inputs](RUNNING_SCENARIOS.md) for the full configuration schema reference.

### Priority Demonstration S14: Conditional Compensation with Retained Recovery Obligation
A workflow is compiled by `WorkflowCompiler`, an immutable `PreDispatchInversePlan` is sealed before a forward host payout adjustment (+USD 150, v7 $\rightarrow$ v8, USD 1,150), and an intervening cleaning fee (-USD 50) advances the host account to USD 1,100 at version 9. When conditional compensation executes with `If-Match: 8`, the host ledger returns `412 Precondition Failed`.

```bash
python -m rollback_control demo --scenario S14 --mode mock --config configs/s14_compensation.json
```

**Key Invariants Evaluated (`runs/s14_<exec_id>_<ts>_<id>/s14_trace.json` + pure `config.json`):**
1. Host account balance remains exactly USD 1,100 at version 9 (zero lost updates; intervening cleaning fee preserved).
2. `HOST_RECOVERY_OBLIGATION` transitions to `CONFLICT_BLOCKED` (`auth_revision`: 1 $\rightarrow$ 2).
3. Ops repair ticket `ticket_001` (dispatched via `CredentialHoldingGateway`) is cryptographically signed, verified by `VERIFIER_WORK_ITEM_HANDOFF`, and atomically linked to `edge_status` (`auth_revision`: 2 $\rightarrow$ 3) while retaining `HOST_RECOVERY_OBLIGATION` as `CONFLICT_BLOCKED`.
4. Gate 1 strictly blocks premature `send_completion_notification` (`BLOCKED_BY_ORIGINAL_OBLIGATION`).
5. A constrained pending status notice (`TPL_HOST_ADJUSTMENT_PENDING_V1`, `RECOVERY_INVESTIGATION_PENDING`) is authorized with a signed single-use token, claimed at Gate 2, and dispatched from committed immutable outbox bytes via `CredentialHoldingGateway`.

### Priority Demonstration S24: Invalidation of Stale Queued Message Before Dispatch
A pending status message (`TPL_HOST_ADJUSTMENT_PENDING_V1`) is authorized and queued in `outbox` at `auth_revision = 3` (`t = 40s`). While queued, a billing operator applies manual recovery (-USD 150, v9 $\rightarrow$ v10, USD 950) at `t = 45s`, and `resolve_original_obligation()` verifies HMAC-signed `VERIFIER_HOST_RECOVERY` evidence with temporal closure (`if_match_version_verified: True`), transitioning `HOST_RECOVERY_OBLIGATION` to `RESOLVED` and advancing `auth_revision` to `4`. A delayed worker attempts Gate 2 dispatch claim at `t = 50s`.

```bash
python -m rollback_control demo --scenario S24 --mode mock --config configs/s24_stale_invalidation.json
```

**Key Invariants Evaluated (`runs/s24_<exec_id>_<ts>_<id>/s24_trace.json` + pure `config.json`):**
1. Gate 2 executes a single `BEGIN IMMEDIATE` claim transaction immediately before wire transmission.
2. Detected mismatch: stored outbox revision guard (`auth_rev = 3`) does not match current execution state (`auth_rev = 4`), and the blocking obligation is `RESOLVED`.
3. Gate 2 rejects with `REVISION_GUARD_FAILED`, transitions the outbox row to `STALE_BLOCKED`, and permanently suppresses external delivery.
4. External wire delivery count remains exactly `0`.

### Additional Executable Demonstrations: S01 & S02
Running both supplied S01 configs preserves both runs in separate `runs/s01_<exec_id>_<ts>_<id>/` folders (each containing pure `config.json` and `dispute_overlap_trace.json` with build-commit provenance). In the final comparison step, the `$400 USD` processor-only run keeps `PAYMENT_REFUND_OBLIGATION=OPEN` and blocks the completion notice (`mock_recipient_delivery_count=1`), whereas the `€750 EUR` `FINAL` issuer-posting run resolves `PAYMENT_REFUND_OBLIGATION=RESOLVED` and delivers the completion notice (`mock_recipient_delivery_count=2`) while `DISPUTE_MUTUAL_EXCLUSION` remains `ACTIVE` blocking further credit actions:
```bash
# S01: Refund timeout, bank dispute overlap ($800 retained), worker restart reuse, retry withholding & post-posting completion comparison
python -m rollback_control demo --scenario S01 --mode mock --config configs/s01_dispute_overlap.json
python -m rollback_control demo --scenario S01 --mode mock --config configs/s01_with_issuer_posting.json

# S02: Multi-resource offboarding reassignment (ALL_SUBJECTS_MATCH partial-witness rejection, work-item handoff, native-fence closure)
python -m rollback_control demo --scenario S02 --mode mock --config configs/s02_reassignment.json
```

---

## 3. Executed Baseline Comparison

We compare the proposed controller (`CoordinatorLedger` + `CredentialHoldingGateway`) directly against a conventional Saga/Outbox baseline (`ConventionalBaselineCoordinator` with ephemeral token keys, unguarded queue dispatch, blind snapshot rollbacks, and blind retries past deduplication horizons):

```bash
python -m rollback_control benchmark
```

### Empirical Results Table (`runs/baseline_comparison.json`)

| Dimension | External Fault Injected | Proposed Controller Result | Conventional Baseline Result | Defect Prevented |
| :--- | :--- | :--- | :--- | :--- |
| **Worker Restart & Token Refresh** | Worker crashes after dispatch; restarts with fresh token | Reuses occurrence row (`EXISTING_REUSED`); 1 refund ($400) | Creates new row; 2 refunds ($800) | Duplicate Remote Financial Execution |
| **Delayed Queue Worker Race** | Manual recovery resolves conflict during queue delay | Gate 2 suppresses stale claim (`STALE_BLOCKED`); 0 notices sent | Unguarded dispatch sends stale notice (1 sent) | Stale-Authority Dispatch & Inaccurate User Notice |
| **Intervening Concurrent Modification** | Cleaning fee deduction (-$50) changes version $8 \rightarrow 9$ | `412 Precondition Failed` prevents overwrite; manual recovery yields $950 (cleaning fee preserved) | Blind restore overwrites to $1,000 ($50 lost update) | Lost Financial Updates / Blind Overwrites |
| **Deduplication Window Expiration** | 5s latency pushes retry arrival to $t=63\text{s}$ after 60s cache expired at $t=61\text{s}$ | Acceptance-interval check blocks unsafe retry ($400 debited) | Blind retry arrives past window; duplicate debit ($800) | Silent Double-Refund at Processor Boundary |
| **Credit Overlap Accounting** | Cardholder disputes charge while platform refund is unconfirmed | $800 overlap retained; Gate 1 blocks platform retry ($800 total) | Platform retry executes; customer credited $1,200 on $400 charge | Overlapping Credit Over-Allocation (300% exposure) |

---

## 4. 5-Factor Dynamic Ablation Suite

To independently verify the contribution of each control mechanism (`src/rollback_control/benchmarks/ablations.py`), run:

```bash
python -m rollback_control verify --suite ablations
```

| Ablation ID | Control Mechanism Under Test | Conventional Ablation Condition | Fault Injected | Proposed vs. Baseline Divergence |
| :--- | :--- | :--- | :--- | :--- |
| **ABL-01** | Stable Logical Occurrence Key | `CoordinatorLedger(key_by_token=True)` | Worker restarts with fresh token for same action | Proposed: single row reused, 1 refund ($400)<br/>Baseline: duplicate row created, 2 refunds ($800) |
| **ABL-02** | Gate 2 Monotonic Clock & Revision Guards | `CoordinatorLedger(disable_gate2_guards=True)` | Intervening verified recovery resolves obligation during queue delay | Proposed: `STALE_BLOCKED`, 0 notices sent<br/>Baseline: bypassed recheck, 1 stale notice sent |
| **ABL-03** | Deduplication Acceptance-Interval Contract | Blind retry bypassing `evaluate_retry_acceptance_interval` | 5s network latency pushes arrival to $t=63\text{s}$ (retention expired at $t=61\text{s}$) | Proposed: retry blocked, $400 debited<br/>Baseline: blind retry executed, $800 debited |
| **ABL-04** | Conserved-Capacity Credit Exposure Ledger | Scalar matching bypassing `CreditExposureManager` & dispute block | Bank dispute webhook arrives while refund outcome is unknown | Proposed: Gate 1 blocks retry, $800 total credit retained<br/>Baseline: blind retry executed, $1,200 credited on $400 charge |
| **ABL-05** | Conditional Write (`If-Match`) & Inverse Plan | `SimulatorGroundTruth.host_ledger_blind_restore(...)` | Intervening -$50 cleaning fee at v8 $\rightarrow$ v9 | Proposed: `412` conflict preserved fee; $950 after manual recovery<br/>Baseline: blind restore to $1,000 ($50 lost update) |

---

## 5. Full Verification & Automated Test Suite

Run all automated verification suites (5/5 automated acceptance code checks + 3 governance gate reports — also passing from an installed wheel in an empty directory outside the repo — 5 ablations, and 5 baseline comparisons) and all 74 unit/integration/hardening/packaging tests:

```bash
# On Windows PowerShell, set $env:PYTHONIOENCODING = "utf-8" first for Unicode symbols.
python -m rollback_control verify --suite all
python tests/run_tests.py
```

---

## 6. Separating Evaluator Oracle from Controller State

A core requirement of rigorous evaluation is absolute isolation of the **evaluation oracle** from the **decision controller**:
- Controller decision logic resides in `rollback_control.core.ledger.CoordinatorLedger` (backed by `SQLiteStorageEngine`, `WorkflowCompiler`, `EvidenceVerifierRegistry`, and `CredentialHoldingGateway`). It reads only durable ledger state and explicit authenticated inputs (signed tokens, signed evidence, capability manifests).
- Physical participant state resides in `rollback_control.simulation.ground_truth.SimulatorGroundTruth`. The controller has zero read access to hidden simulator dictionaries (`payments`, `host_accounts`, `processor_idempotency_cache`, `work_items`, `delivered_notifications`).
- When `sim.bind_gateway(coord.gateway)` is enabled (as in all four CLI scenarios), effect-bearing participant methods also enforce that calls originate exclusively from `CredentialHoldingGateway` carrying its participant credential.
- Invariants are verified by inspecting `SimulatorGroundTruth` physical state *after* the controller has finalized its decisions.
