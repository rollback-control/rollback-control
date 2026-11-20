# Reproducing the Research

This guide provides researchers, formal methods specialists, and peer reviewers with complete, deterministic reproduction procedures for the experiments, invariant assertions, ablations, and baseline comparisons described in the Rollback and Chargeback Recovery specification.

---

## 1. Experimental Environment & Determinism

All simulations and tests run deterministically with fixed global random seeds using standard Python libraries:
- **Python Version:** Reference $\ge 3.12$ (Tested on Python 3.12, 3.13, 3.14, and 3.15).
- **Deterministic Seed:** `SEED = 20261028` (or `20261025` for legacy trace verification).
- **Zero Third-Party Dependencies:** Pure standard library execution ensures zero dependency drift across environments.

```bash
# Verify environment readiness
python -m rollback_control doctor
```

---

## 2. Priority Demonstrations: S14 and S24

To reproduce the priority worked demonstrations:

### Scenario S14: Conditional Compensation with Retained Recovery Obligation
In this scenario, a forward host payout adjustment (+USD 150) is followed by an intervening cleaning fee (-USD 50) modifying host account balance to USD 1,100 at version 9. When a rollback is attempted with `If-Match: 8`, the host ledger service returns `412 Precondition Failed`.

```bash
python -m rollback_control demo --scenario S14 --mode mock
```

**Key Invariants Evaluated:**
1. Host account balance remains exactly USD 1,100 at version 9 (the intervening cleaning fee deduction is not clobbered).
2. The recovery coordinator transitions `HOST_RECOVERY_OBLIGATION` into `CONFLICT_BLOCKED`.
3. An ops repair ticket (`ticket_001`) satisfies only the status-notification edge.
4. Gate 1 strictly blocks any premature `send_completion_notification` (`BLOCKED_BY_ORIGINAL_OBLIGATION`).
5. A constrained `Adjustment Pending` message under approved template `TPL_HOST_ADJUSTMENT_PENDING_V1` is authorized and dispatched.

### Scenario S24: Invalidation of Stale Queued Message Before Dispatch
In this scenario, an outbox message ("Adjustment Pending") was authorized at authorization revision 3. While the message resides in the dispatch queue, a billing operator completes manual recovery at $t=45$, resolving the conflict obligation and advancing the authorization revision to 4. A delayed worker attempts Gate 2 dispatch claim at $t=50$.

```bash
python -m rollback_control demo --scenario S24 --mode mock
```

**Key Invariants Evaluated:**
1. Gate 2 re-checks current authority immediately before wire transmission.
2. Detected mismatch: stored outbox guard (`auth_rev=3`) does not match current state (`auth_rev=4`), and the blocking obligation has transitioned to `RESOLVED`.
3. Gate 2 marks the outbox row `STALE_BLOCKED` and suppresses external delivery.
4. External wire delivery count remains exactly zero.

---

## 3. Executed Baseline Comparison

We compare the proposed controller directly against a reasonable conventional baseline (Sagas / Transactional Outbox pattern with ephemeral tokens, unguarded queue dispatch, blind snapshot rollbacks, and blind retries near cache horizons).

```bash
python -m rollback_control benchmark
```

### Empirical Results Table

| Dimension | External Fault Injected | Proposed Controller Result | Conventional Baseline Result | Defect Prevented |
| :--- | :--- | :--- | :--- | :--- |
| **Worker Restart & Token Refresh** | Worker crashes after dispatch; restarts with fresh token | Reuses occurrence row; 1 refund ($400) | Creates new row; 2 refunds ($800) | Duplicate Remote Execution |
| **Delayed Dispatch Race** | Intervening recovery resolves issue during queue latency | Suppresses stale claim; 0 notices sent | Unguarded send; 1 stale notice sent | Inaccurate Stale User Notice |
| **Intervening Concurrent Update** | Cleaning fee deduction (-$50) changes version $8 \rightarrow 9$ | 412 rejected; cleaning fee preserved ($1,100) | Blind restore clobbers cleaning fee ($1,000) | Lost Financial Updates ($50 lost) |
| **Deduplication Retention Expiry** | 5s latency pushes arrival to $t=63$ (cache expired at 61) | Window check blocks unsafe retry ($400 debited) | Blind retry executed; duplicate refund ($800) | Duplicate Refund at Processor |
| **Credit Overlap Accounting** | Dispute arrives while platform refund is unconfirmed | $800 overlap retained; platform retry blocked | Platform retry executed; customer gets $1,200 | Overlapping Credit Allocation |

---

## 4. 5-Factor Dynamic Ablation Suite

To independently verify the contribution of each algorithmic mechanism, run the automated ablation engine:

```bash
python -m rollback_control verify --suite ablations
```

| Ablation ID | Control Mechanism Under Test | Conventional Ablation Switch | Fault Injected | Proposed vs Baseline Divergence |
| :--- | :--- | :--- | :--- | :--- |
| **ABL-01** | Stable Logical Occurrence Key | `key_by_token = True` | Worker restart with fresh token | Proposed: 1 refund ($400)<br/>Baseline: 2 refunds ($800) |
| **ABL-02** | Gate 2 Monotonic Revision Guards | `disable_gate2_guards = True` | Intervening recovery resolution | Proposed: 0 notices sent<br/>Baseline: 1 stale notice sent |
| **ABL-03** | Deduplication Acceptance Contract | Blind retry near boundary | 5s network latency past 60s cache | Proposed: retry blocked<br/>Baseline: duplicate debit |
| **ABL-04** | Conserved-Capacity Credit Ledger | Scalar matching on receipts | Dispute arrives during unconfirmed refund | Proposed: retry blocked<br/>Baseline: $1,200 credited |
| **ABL-05** | Conditional Write (`If-Match`) | `host_ledger_blind_restore` | Intervening transaction at v8 $\rightarrow$ v9 | Proposed: v9 fee preserved<br/>Baseline: $50 lost update |

---

## 5. Separating Evaluator Oracle from Controller State

A critical requirement of rigorous research reproduction is the absolute isolation of the **evaluation oracle** from the **decision controller**:
- Controller decision logic resides in `rollback_control.core.ledger.CoordinatorLedger`. It only reads inputs provided through explicit method arguments (`tokens`, `evidence`, `retained_obligations`).
- Physical participant state resides in `rollback_control.simulation.ground_truth.SimulatorGroundTruth`. The controller has zero read access to simulator internal dictionaries (`payments`, `host_accounts`, `processor_idempotency_cache`).
- Invariants are verified by inspecting the simulator's physical ground truth *after* the controller has finalized its decisions.
