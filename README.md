# `rollback_control`

**A Distributed Recovery Controller with Retained Obligations and Two-Gate Authorization**

[![Release](https://img.shields.io/badge/release-0.1.0a1-blue.svg)](https://github.com/nilotpalde/rollback-control/releases)
[![Python](https://img.shields.io/badge/python-3.12%20%7C%203.13%20%7C%203.14%20%7C%203.15-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-Apache%202.0-green.svg)](LICENSE)
[![Acceptance](https://img.shields.io/badge/acceptance-8%2F8%20passing-brightgreen.svg)](runs/acceptance_verification.json)
[![Tests](https://img.shields.io/badge/tests-16%2F16%20passing-brightgreen.svg)](tests/)
[![Dependencies](https://img.shields.io/badge/dependencies-zero%20(standard%20library)-informational.svg)](pyproject.toml)

---

## 1. Executive Overview

`rollback_control` coordinates distributed recovery and inverse compensation across multi-participant refund, chargeback, and rollback workflows.

In distributed marketplaces and fintech systems, traditional Saga orchestrators and standard Transactional Outbox patterns fail under concurrent faults and administrative intervention:

1. **Worker Crash & Ephemeral Token Resubmission:** Standard outboxes key dispatch records by ephemeral worker tokens. When a worker crashes after wire dispatch and restarts with a new token, a duplicate external transaction (e.g., a second $400 refund) is dispatched.
2. **Clobbered Concurrent Balance Updates:** When compensating an earlier account credit, blind state restoration clobbers intervening legitimate transactions (e.g., an intervening $50 cleaning fee deduction), causing material balance discrepancies.
3. **Ghost / Stale Wire Notifications:** A customer notification ("Investigation Pending") is queued in an outbox. Before the delayed queue worker dispatches it, an operations engineer manually resolves the incident. The conventional queue worker dispatches the stale message anyway, misleading the customer.
4. **Dispute / Refund Exposure Races:** A customer initiates a merchant refund while concurrently filing an issuer chargeback. Without a conserved-capacity credit model, systems either double-refund or erroneously claim bank-level prevention.

`rollback_control` provides a formal, zero-dependency, crash-safe state machine that solves these failure modes through three primary mechanisms:
- **Two-Gate Atomic Authorization:** Separates logical authorization (Gate 1) from wire-level dispatch eligibility (Gate 2).
- **Retained Recovery Obligations:** Retains unresolved financial obligations in a `CONFLICT_BLOCKED` state when conditional inverse compensation fails (e.g., `412 Precondition Failed`), allowing status notifications to proceed without prematurely closing financial debts.
- **Conserved-Capacity Exposure Ledger:** Explicitly accounts for overlapping customer credit balances ($400 platform refund + $400 issuer dispute = $800 total customer exposure) without issuing duplicate platform compensations.

---

## 2. Architecture: The Two-Gate Pipeline

```mermaid
flowchart TD
    subgraph Trigger["Trigger / Repair Event"]
        E["Incoming Action / Compensation Trigger"]
    end

    subgraph Gate1["GATE 1: ATOMIC AUTHORIZATION"]
        G1_1["1. Validate Single-Use Token"]
        G1_2["2. Check Trust Registry Epoch"]
        G1_3["3. Enforce Obligation & Predicate Rules"]
        G1_4["4. Anti-Smuggling Template Validation"]
        G1_5["5. Hash Canonical Request Digest (SHA-256)"]
        G1_6["6. Bind Stable Occurrence Key:<br/>(tenant_id, execution_id, occurrence_id)"]
    end

    subgraph Storage["DURABLE RELATIONAL OUTBOX"]
        OB[("Outbox Row<br/>• Stable Occurrence Identity<br/>• Monotonic Revision Guards<br/>• Monotonic Expiry Deadline<br/>• Status: UNCLAIMED")]
    end

    subgraph Gate2["GATE 2: GUARDED DISPATCH-CLAIM"]
        G2_1["1. Monotonic Clock Deadline Check<br/>(sim_time < dispatch_deadline)"]
        G2_2["2. Monotonic Revision Vector Check<br/>(current_auth_rev == stored_auth_rev)"]
        G2_3["3. Continuing Obligation Validity Check<br/>(blocking obligation remains unresolved)"]
        G2_4{"All Checks Pass?"}
        G2_Pass["Transition: CLAIMED"]
        G2_Fail["Transition: STALE_BLOCKED<br/>(Wire Dispatch Suppressed)"]
    end

    subgraph Wire["EXTERNAL WIRE DISPATCH"]
        W1["External Payment API"]
        W2["External Notification Gateway"]
        W3["External Host Ledger"]
    end

    E --> G1_1
    G1_1 --> G1_2 --> G1_3 --> G1_4 --> G1_5 --> G1_6
    G1_6 --> OB
    OB --> G2_1
    G2_1 --> G2_2 --> G2_3 --> G2_4
    G2_4 -- Yes --> G2_Pass --> W1 & W2 & W3
    G2_4 -- No --> G2_Fail
```

---

## 3. Quickstart (Under 2 Minutes, Zero Credentials)

`rollback_control` requires only the Python standard library. No PostgreSQL, Redis, RabbitMQ, or cloud credentials are required to evaluate, simulate, or test the full state machine.

### Installation

Requires Python 3.12+ (tested across Python 3.12, 3.13, 3.14, and 3.15 on Linux, macOS, and Windows):

```bash
# 1. Clone repository
git clone https://github.com/nilotpalde/rollback-control.git
cd rollback-control

# 2. Create and activate a local virtual environment
python3 -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate

# 3. Install in editable mode (zero pip dependencies)
pip install -e .
```

### CLI Verification & Diagnostics

```bash
# 1. Run environment, schema, and secret exposure diagnostics
rollback-control doctor

# 2. Run Priority Demonstration S14 (Conditional compensation with retained obligation)
rollback-control demo --scenario S14 --mode mock

# 3. Run Priority Demonstration S24 (Stale queued message invalidation)
rollback-control demo --scenario S24 --mode mock

# 4. Run full acceptance verification suite (8/8 release criteria)
rollback-control verify --suite acceptance

# 5. Run executed baseline comparison benchmark
rollback-control benchmark
```

---

## 4. Python API Example

```python
from rollback_control.core.ledger import CoordinatorLedger

# Initialize the recovery coordinator
coord = CoordinatorLedger()

tenant_id = "tenant_mkt"
exec_id = "exec_demo_01"
token = {"token_id": "T_DEMO_01", "trust_epoch": 1}
occ_id = "occ_refund_101"
params = {
    "payment_id": "pay_901",
    "amount": 400,
    "currency": "USD",
    "idempotency_key": "idemp_101"
}

# --- GATE 1: Atomic Authorization ---
# Creates or reuses a durable outbox row keyed strictly by (tenant, exec, occurrence_id)
# Survives worker restarts and ephemeral token refreshes
auth_result = coord.gate1_authorize(
    tenant_id=tenant_id,
    exec_id=exec_id,
    token=token,
    occurrence_id=occ_id,
    participant_id="processor_pay_v1",
    op_name="refund",
    params=params,
    deadline=100
)
print("Gate 1 Status:", auth_result["status"])  # CREATED

# --- GATE 2: Guarded Dispatch-Claim ---
# Re-checks monotonic clock deadline, revision vectors, and obligation state
# immediately prior to wire transmission
claim_result = coord.gate2_claim(tenant_id, exec_id, occ_id)
print("Gate 2 Claimed:", claim_result["success"])  # True
print("Dispatch State:", claim_result["outbox_record"]["dispatch_state"])  # CLAIMED
```

---

## 5. Priority Demonstration Scenarios

| Scenario | Core Failure Injected | Conventional Baseline Failure | `rollback_control` Execution | Invariant Preserved |
| :--- | :--- | :--- | :--- | :--- |
| **S14** | Rollback attempted on host account after intervening cleaning fee ($50 deduction) | Blind restore resets balance to $1,000, clobbering the cleaning fee ($50 lost update) | Conditional inverse (`If-Match: 8`) fails with `412`; obligation transitions to `CONFLICT_BLOCKED`; repair ticket linked; pending notice authorized | Cleaning fee preserved at $1,100 (v9); premature completion notification strictly blocked at Gate 1 |
| **S20** | Unconfirmed $400 platform refund times out while cardholder files $400 bank chargeback | Platform retries refund independently, causing duplicate refund ($800 paid on a $400 dispute) | Conserved-capacity credit exposure ledger registers bank dispute without duplicate retry | Platform duplicate retry suppressed; exposure bounded at exactly $800 |
| **S24** | Pending notice queued; operator manually resolves incident before delayed queue worker dispatches | Delayed queue worker sends stale "Investigation Pending" message after incident was resolved | Gate 2 detects `auth_revision` bump (v3 $\rightarrow$ v4) and obligation resolution; transitions outbox row to `STALE_BLOCKED` | Stale notification permanently suppressed; exactly 0 ghost notices sent to user |

For step-by-step trace explanations, see the [S14 & S24 Technical Walkthrough](docs/S14_S24_WALKTHROUGH.md).

---

## 6. Empirical Ablation Findings

The 5-factor ablation engine tests invariant preservation when individual mechanisms are disabled under identical fault schedules:

| Ablation Switch | Fault Scenario | Invariant Violated When Disabled |
| :--- | :--- | :--- |
| `key_by_token=True` | Worker crashes, restarts with fresh token | **Duplicate Outbox Row Created**; duplicate external refund issued ($800 total refund). |
| `disable_gate2_guards=True` | Incident resolved before delayed queue dispatch | **Stale Notice Wire Emission**; customer receives false "Investigation Pending" alert. |
| `host_ledger_blind_restore=True` | Intervening balance modification | **Lost Update ($50 clobbered)**; host cleaning fee erased. |
| `disable_dedup_contract=True` | Network timeout during refund dispatch | **Duplicate Wire Call**; processor duplicate settlement. |
| `disable_exposure_ledger=True` | Overlapping platform refund and issuer dispute | **Unbounded Credit Exposure**; missing dispute reconciliation record. |

---

## 7. Project Layout

```
rollback-control/
├── src/rollback_control/           # Core library package
│   ├── core/                       # Decision core, models, predicates, coordinator ledger
│   ├── adapters/                   # Declared capability manifests and provider adapters
│   ├── storage/                    # SQLite and PostgreSQL relational DDL engines
│   ├── reconciliation/             # Conserved-capacity credit exposure ledger
│   ├── scenarios/                  # S14, S20, S24 executable scenarios
│   ├── simulation/                 # Isolated ground-truth evaluation harness
│   ├── verification/               # Acceptance checklist assertions (8/8)
│   ├── benchmarks/                 # Baseline comparison and 5-factor ablation suites
│   ├── cli.py                      # CLI entrypoint (doctor, demo, verify, benchmark)
│   └── __main__.py                 # python -m rollback_control support
├── tests/                          # Automated test suite (16 tests, 100% passing)
│   ├── run_tests.py                # Standalone test runner
│   ├── test_durable_concurrency.py # Disk crash recovery and atomic claim races
│   ├── test_evidence_authority.py  # Gate 1 & Gate 2 guard enforcement
│   ├── test_identity_uncertainty.py# Stable occurrence identity survival
│   ├── test_money_reconciliation.py# Credit exposure ledger and dispute overlap
│   └── test_s14_s24_scenarios.py   # End-to-end scenario execution tests
├── docs/                           # Technical documentation
│   ├── ARCHITECTURE_AND_CONTRACTS.md # Formal mathematical models and adapter schemas
│   ├── ORGANIZATIONAL_INTEGRATION.md # 6-phase enterprise adoption roadmap & runbooks
│   ├── REPRODUCE_RESEARCH.md       # Deterministic research reproduction protocol
│   └── S14_S24_WALKTHROUGH.md      # Detailed event traces and decision explanations
├── examples/                       # Executable sample scripts
│   ├── quickstart.py               # Minimal two-gate walkthrough
│   ├── s14_demo.py                 # S14 conditional compensation demonstration
│   └── s24_demo.py                 # S24 stale invalidation demonstration
├── runs/                           # Trace logs and machine-readable execution fixtures
├── editable_drawings/              # Vector SVG architecture diagrams (FIG_01 to FIG_08)
├── pyproject.toml                  # PEP 517/660 package specification
├── backend.py                      # Pure Python build backend (zero external dependencies)
├── CITATION.cff                    # Academic citation metadata
├── CONTRIBUTING.md                 # Contributor guidelines and testing standards
├── LICENSE                         # Apache License, Version 2.0
├── NOTICE                          # Copyright and attribution notice
└── SECURITY.md                     # Security policy and private vulnerability reporting
```

---

## 8. Guided Documentation Sitemap

* **Researchers & Peer Reviewers:**
  * [Reproduce the Research](docs/REPRODUCE_RESEARCH.md) — Deterministic reproduction of 24 scenarios, trace fixtures, and ablation matrices.
  * [S14 & S24 Walkthrough](docs/S14_S24_WALKTHROUGH.md) — Event-by-event walkthrough of conditional inverse compensation and stale notice suppression.
  * [Architecture & Contracts](docs/ARCHITECTURE_AND_CONTRACTS.md) — Formal mathematical definitions of monotonic revision vectors and interface manifests.
* **Platform Engineers & Reliability Architects:**
  * [Organizational Integration Guide](docs/ORGANIZATIONAL_INTEGRATION.md) — 6-phase adoption pipeline: local evaluation $\rightarrow$ workflow mapping $\rightarrow$ shadow mode $\rightarrow$ sandbox pilot.
  * [Relational Schema & DDL](docs/ARCHITECTURE_AND_CONTRACTS.md) — Production PostgreSQL 15+ and SQLite DDL with serializable row-level fencing.

---

## 9. Running the Test Suite

Run all unit, concurrency, and scenario tests with zero external test runners:

```bash
python tests/run_tests.py
```

Expected output:
```
Ran 16 tests in 0.013s

OK
```

---

## 10. Security & Vulnerability Reporting

Please report security vulnerabilities and sensitive correctness defects through private disclosure channels as described in [SECURITY.md](SECURITY.md). Do not file public GitHub issues containing credentials, customer payment details, or non-public agreements.

---

## 11. Citation

If you use `rollback_control` in your research or systems work, please cite it using [CITATION.cff](CITATION.cff) or the following format:

```bibtex
@software{rollback_control_2026,
  author = {De, Nilotpal and Datta, Amit and Ghose, Rishu and Pal, Biplab},
  title = {rollback\_control: A Distributed Recovery Controller with Retained Obligations and Two-Gate Authorization},
  year = {2026},
  version = {0.1.0a1},
  url = {https://github.com/nilotpalde/rollback-control}
}
```

---

## 12. License & Attribution

Distributed under the **Apache License, Version 2.0**. See [LICENSE](LICENSE) and [NOTICE](NOTICE) for full terms.
