# `rollback_control`

**A Distributed Recovery Controller with Retained Obligations and Two-Gate Authorization**

[![Release](https://img.shields.io/badge/release-0.1.0a1-blue.svg)](https://github.com/nilotpalde/rollback-control/releases)
[![Python](https://img.shields.io/badge/python-3.12%20%7C%203.13%20%7C%203.14%20%7C%203.15-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-Apache%202.0-green.svg)](LICENSE)
[![Acceptance](https://img.shields.io/badge/acceptance-8%2F8%20passing-brightgreen.svg)](runs/acceptance_verification.json)

---

## 1. Executive Overview

`rollback_control` coordinates distributed recovery across multi-participant refund, chargeback, and rollback workflows. In distributed marketplaces, traditional Sagas and basic outbox patterns fail when:
1. An unconfirmed refund times out while a cardholder initiates an independent issuer dispute chargeback.
2. A host ledger adjustment is rolled back after intervening legitimate transactions (e.g. cleaning fees) have already modified the account balance.
3. A queued customer-facing notification becomes stale because manual operations resolved the incident before delayed worker dispatch.

`rollback_control` resolves these fundamental failure modes through an orthogonal state architecture:
- **Two-Gate Atomic Authorization:** Gate 1 registers immutable outbox rows keyed by a **stable logical occurrence identity** `(tenant_id, execution_id, occurrence_id)` surviving worker crashes and token refreshes. Gate 2 re-checks current authority, monotonic clock deadlines, and revision vectors immediately prior to external wire transmission.
- **Retained Recovery Obligations:** When conditional inverse compensation fails (e.g., `412 Precondition Failed`), the underlying recovery obligation is retained in a `CONFLICT_BLOCKED` state. Repair evidence (such as a ticketing handoff) satisfies only the user status-notification edge while the financial recovery obligation remains open for human operations.
- **Conserved-Capacity Credit Exposure Ledger:** Retains overlapping credit ($400 platform refund + $400 issuer bank dispute = $800 total customer credit) for dispute reconciliation without claiming bank-level prevention, while preventing duplicate platform retries.

---

## 2. Quickstart (Under 5 Minutes, Zero Credentials)

### Installation

Prerequisites: Python 3.12+ (tested on Python 3.12, 3.13, 3.14, and 3.15 across Linux, macOS, and Windows).

```bash
# 1. Clone repository and create local virtual environment
git clone https://github.com/nilotpalde/rollback-control.git
cd rollback-control
python3 -m venv .venv

# On Linux / macOS:
source .venv/bin/activate

# On Windows:
# .venv\Scripts\activate

# 2. Install editable distribution (standard library only, zero pip prerequisites)
pip install -e .
```

### Diagnostics & Verification

```bash
# 1. Run environment and storage diagnostics
python -m rollback_control doctor

# 2. Run Priority Demonstration S14 (Conditional compensation with retained obligation)
python -m rollback_control demo --scenario S14 --mode mock

# 3. Run Priority Demonstration S24 (Stale queued message invalidation)
python -m rollback_control demo --scenario S24 --mode mock

# 4. Verify full acceptance suite (8 Release Checklist criteria)
python -m rollback_control verify --suite acceptance

# 5. Run executed baseline comparison
python -m rollback_control benchmark
```

---

## 3. Two Entry Paths

Depending on your objective, choose one of two guided paths:

### Path A: [Reproduce the Research](docs/REPRODUCE_RESEARCH.md)
For distributed systems researchers, formal methods engineers, and peer reviewers:
- Replay synthetic trace fixtures (24 scenarios, 240 cases, 1,460 observed events).
- Inspect the executed comparison between the conventional baseline (Sagas / Outboxes) and `rollback_control` under identical fault schedules.
- Run the 5-factor ablation engine verifying invariant preservation across feature switches (`key_by_token`, `disable_gate2_guards`, `disable_dedup_contract`, `disable_exposure_ledger`, `host_ledger_blind_restore`).
- Verify hidden-truth evaluator oracle isolation.

### Path B: [Integrate into an Organization](docs/ORGANIZATIONAL_INTEGRATION.md)
For production platform teams, payment architects, and reliability engineers:
- **6-Phase Adoption Pipeline:** Local Evaluation $\rightarrow$ Workflow Mapping $\rightarrow$ Historical Replay $\rightarrow$ Shadow Operation $\rightarrow$ Controlled Sandbox Pilot $\rightarrow$ Broader Deployment.
- **Durable Relational Persistence:** PostgreSQL 15+ and SQLite DDL, atomic transaction boundaries, and row-level fencing.
- **Adapter Contracts:** Capability manifests, idempotency retention windows, and explicit error handling.
- **Operations & Runbooks:** Telemetry, metrics, alert thresholds, graceful shutdown, and disaster recovery procedures.

---

## 4. Priority Demonstrations: S14 & S24

| Scenario | Core Failure Injected | Conventional Baseline Failure | `rollback_control` Execution | Invariant Preserved |
| :--- | :--- | :--- | :--- | :--- |
| **S14** | Rollback attempted on host account after intervening cleaning fee ($50 deduction) | Blind restore restores prestate balance $1,000, clobbering cleaning fee ($50 lost update) | Conditional inverse (`If-Match: 8`) fails with `412`; transitions to `CONFLICT_BLOCKED`; repair ticket linked; pending notice authorized | Cleaning fee preserved at $1,100 (v9); premature completion notice strictly blocked at Gate 1 |
| **S24** | Pending message queued; billing operator manually completes recovery before delayed queue worker dispatches | Delayed queue worker sends stale "Investigation Pending" message after incident is resolved | Gate 2 detects `auth_revision` bump (v3 $\rightarrow$ v4) and obligation resolution; marks outbox row `STALE_BLOCKED` | Stale message permanently suppressed; 0 ghost notices sent to user |

For complete line-by-line event traces and decision explanations, see [S14 & S24 Walkthrough](docs/S14_S24_WALKTHROUGH.md).

---

## 5. System Architecture & Two-Gate Pipeline

```
               [ INCOMING TRIGGER / REPAIR EVENT ]
                               │
                               ▼
┌─────────────────────────────────────────────────────────────┐
│              GATE 1: ATOMIC AUTHORIZATION                   │
│  - Single-use token consumption check                       │
│  - Trust registry epoch validation                          │
│  - Predicate & Obligation enforcement (Blocks premature comp)│
│  - Approved template schema & anti-smuggling validation      │
│  - Canonical request digest hashing (SHA-256)               │
│  - Stable Logical Occurrence Key: (tenant, exec, occ_id)    │
│  - Atomically commits Outbox row with revision guards       │
└──────────────────────────────┬──────────────────────────────┘
                               │
                      [ Durable Outbox ]
                               │
                               ▼
┌─────────────────────────────────────────────────────────────┐
│            GATE 2: GUARDED DISPATCH-CLAIM                   │
│  - Monotonic clock deadline check (sim_time < deadline)     │
│  - Monotonic revision vector guard check (auth_rev match)    │
│  - Continuing permission check (Obligation state un-resolved)│
│  - Atomic transition: UNCLAIMED ──> CLAIMED or STALE_BLOCKED│
└──────────────────────────────┬──────────────────────────────┘
                               │
                               ▼
                    [ External Wire Dispatch ]
```

---

## 6. Project Roadmap & Maturity

| Maturity Tier | Milestone Criteria | Status |
| :--- | :--- | :--- |
| **Research Alpha (v0.1.0a1)** | Installable Python package; offline mock controller; reproducible S14/S24 traces; 8/8 acceptance checks; Apache 2.0 license. | **CURRENT RELEASE** |
| **Integration Beta (v0.2.0b1)** | Durable PostgreSQL runtime; Stripe sandbox adapter; shadow execution harness; live reconciliation runbooks. | Target: Weeks 5–6 |
| **Stable Release (v1.0.0)** | Scoped live pilot verification; material correctness defects resolved; stable public API guarantee. | Governed by Evidence |

---

## 7. Security & Vulnerability Reporting

Please report security vulnerabilities and sensitive correctness defects through private disclosure channels as described in [SECURITY.md](SECURITY.md). Do not file public GitHub issues containing credentials, customer payment details, or non-public agreements.

---

## 8. License & Attribution

Distributed under the **Apache License, Version 2.0**. See [LICENSE](LICENSE) and [NOTICE](NOTICE) for details.
