# `rollback_control`

**A Distributed Recovery Controller with Retained Obligations and Two-Gate Authorization**

[![Release](https://img.shields.io/badge/release-0.1.0a1-blue.svg)](https://github.com/rollback-control/rollback-control/releases)
[![Python](https://img.shields.io/badge/python-3.12%20%7C%203.13%20%7C%203.14%20%7C%203.15-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Acceptance](https://img.shields.io/badge/acceptance-5%2F5%20automated%20passing-brightgreen.svg)](runs/acceptance_verification.json)
[![Tests](https://img.shields.io/badge/tests-132%2F132%20passing-brightgreen.svg)](tests/)
[![Dependencies](https://img.shields.io/badge/dependencies-zero%20(standard%20library)-informational.svg)](pyproject.toml)

---

## 1. Executive Overview

`rollback_control` coordinates distributed recovery, accountable repair handoffs, and inverse compensation across multi-participant refund, chargeback, resource reassignment, and rollback workflows.

In distributed marketplaces, fintech, and enterprise orchestration systems, traditional Saga orchestrators and standard Transactional Outbox patterns fail under concurrent faults, partial observations, and administrative intervention:

1. **Worker Crash & Ephemeral Token Resubmission:** Standard outboxes key dispatch records by ephemeral worker tokens. When a worker crashes after wire dispatch and restarts with a new token, a duplicate external transaction (e.g., a second $400 refund) is dispatched.
2. **Clobbered Concurrent Balance Updates:** When compensating an earlier account credit, blind state restoration clobbers intervening legitimate transactions (e.g., an intervening $50 cleaning fee deduction), causing material balance discrepancies.
3. **Ghost / Stale Wire Notifications:** A pending status notification ("Adjustment / Investigation Pending") is queued in an outbox. Before the delayed queue worker dispatches it, an operations engineer manually resolves the incident. A conventional queue worker dispatches the stale message anyway, misleading the customer or host.
4. **Dispute / Refund Exposure Races & Premature Completion:** A customer initiates a merchant refund while concurrently filing an issuer chargeback, or a workflow hands off a failed step to an ops work item. Without conserved-capacity accounting and separated obligations, systems either double-refund, exceed credit exposure caps, or treat receipt-only handoffs / processor status as final completion.

`rollback_control` provides a formal, zero-dependency, crash-safe state machine backed by a pluggable `StorageBackend` (transactional SQLite by default, with matching 17-table PostgreSQL 15+ DDL) and a dynamic organization workspace & declarative playbook engine (`runtime_config.py`, `playbook_runner.py`) that addresses these failure modes through six core mechanisms:

- **Dynamic Organization Workspaces, Interactive Console & Declarative Playbooks:** Supports zero-argument interactive console execution (`rollback-control`), self-healing external workspace scaffolding (`rollback-control init` generating editable `input/{configs,policies,templates,manifests,workflows}`, `output/`, and `runtime.json`), deterministic 4-tier config discovery (`CLI > --runtime > Workspace > Bundled Defaults`), 4-layer fail-closed validation (`rollback-control validate-config`) with SHA-256 provenance digests, standalone frozen binaries for Windows (`.exe`) and macOS (`.app`) via `packaging/entry.py`, and code-free custom organization playbooks (`rollback-control run --workflow S05`).

- **Workflow Graph Compilation & Manifest-Selected Evidence Verification:** `WorkflowCompiler` validates workflow graphs with 3-color DFS DAG cycle detection and compiles versioned policies and 6 declared provider capability manifests into scoped dependency obligations, a separately retained original-effect obligation, and policy-authorized repair alternatives — persisted together in a single atomic transaction (`atomic_persist_compiled_workflow`). `EvidenceVerifierRegistry` validates cryptographically signed evidence via a pluggable `EvidenceSigner` (`HMACKeyProvider` by default) against manifest-selected verifiers, fail-closed manifest freshness bounds (`strict_manifest_freshness=True` by default), finite predicate expression trees (`TYPED_EQUALITY`, `ENUMERATED_MEMBERSHIP`, `ALL_SUBJECTS_MATCH`), durable monotonic watermarks (`verifier_watermarks`), transaction-allocated unique observation sequences (`effect_evidence`), epoch-bumping key revocation (`trust_keys`), and temporal closure rules (rejecting local timeouts or partial snapshots as proof of original-effect completion).
- **Two-Gate Atomic Authorization & Credential-Holding Gateway:** Separates logical authorization (Gate 1: thread-safe HMAC-signed digest-bound single-use token, capability manifest & validity-mode enforcement, anti-smuggling templates, 7-field revision vector check, fail-closed `ClockAuthority` checks, and stable `(tenant_id, execution_id, occurrence_id)` outbox persistence inside a single SQLite `BEGIN IMMEDIATE` transaction) from wire-level dispatch eligibility (Gate 2: atomic `UNCLAIMED -> CLAIMED` or `STALE_BLOCKED` re-verification). `CredentialHoldingGateway` holds participant credentials outside the proposing boundary, routes through `AdapterRegistry` with manifest-validated `TransportPolicy` guardrails, records `DISPATCHED_PENDING` before transmission, transmits only committed immutable outbox bytes, and normalizes participant outcomes atomically via `atomic_mark_dispatched` (`2xx` $\rightarrow$ `DISPATCHED`/`ACCEPTED` consuming reserved lots; `408`/`429`/`5xx`/transport timeout $\rightarrow$ `UNKNOWN`; definitive non-2xx rejection such as `404`/`412` $\rightarrow$ `DISPATCHED`/`VERIFIED_NO_EFFECT`/`REJECTED` atomically releasing reserved exposure and evidence lots) with fail-safe `TelemetrySink` observability and redacted structured JSON logging.
- **Pre-Dispatch Immutable Inverse Plans & Retained Obligations:** `CompensationController` (`core/compensation.py`) seals a `PreDispatchInversePlan` before forward execution (protected by a SQLite immutability trigger) and stores post-effect evidence separately. When conditional inverse compensation (`If-Match`) fails with `412 Precondition Failed`, the original-effect obligation is retained in `CONFLICT_BLOCKED`, while an atomically qualified `EdgeSatisfactionLink` authorizes only a constrained pending-status notice and strictly blocks completion notices.
- **Conserved-Capacity Credit Exposure Ledger & Consumable Evidence Lots:** Tracks `refund_pending`, `processor_refund_confirmed` (with idempotent per-refund receipt deduplication in `processor_refund_confirmations`), `policy_counted_issuer_exposure`, and `retained_overlap_exposure` (e.g., $400 platform refund + $400 issuer dispute = $800 retained overlap) alongside consumable `evidence_lots` / `lot_allocations`. Processor status and trace references (ARNs) are explicitly separated from `FINAL` issuer-bank posting verification (`VERIFIER_ISSUER_POSTING_FINAL`).
- **Deduplication Acceptance-Interval Contracts & Orthogonal Outcome Tracking:** Tracks four orthogonal outbox states (`dispatch_state`, `remote_effect_state`, `recovery_state`, `outcome_state`). Uncertain timeouts stay `UNKNOWN`, and automatic retries via `RetryController` (`core/retry_controller.py`, `dispatch_automatic_retry`) are permitted only with a trustworthy `ClockAuthority` within the conservative participant retention horizon $E_{\min} = t_0 + L / (1 + \rho)$ (or via a participant-enforced acceptance deadline) with no active dispute block or revision drift.

---

## 2. Architecture Overview

`rollback_control` pairs a **Dynamic Organization Workspace & Interactive CLI Layer** (`cli.py`, `runtime_config.py`, `scenarios/playbook_runner.py`) with a strict **Compile $\rightarrow$ Verify $\rightarrow$ Gate 1 (Atomic Authorization) $\rightarrow$ Durable Outbox $\rightarrow$ Gate 2 (Guarded Dispatch-Claim) $\rightarrow$ `CredentialHoldingGateway` $\rightarrow$ `AdapterRegistry`** control plane, backed by a pluggable `StorageBackend` (17 tables, 2 immutability triggers, 7 secondary indexes in SQLite and PostgreSQL 15+), fail-closed `ClockAuthority`, pluggable `EvidenceSigner`, and fail-safe `TelemetrySink`.

```mermaid
flowchart TD
    subgraph Entry["0. Entrypoints & Dynamic Workspace Engine"]
        MENU["Interactive Console Menu (zero-arg) & CLI (cli.py) / Standalone Binary (packaging/entry.py)"]
        WS["Dynamic Workspace Engine (runtime_config.py): 4-Tier Discovery & 4-Layer Fail-Closed Validator"]
        FILES["Editable Workspace: runtime.json + input/ (configs, policies, templates, manifests, workflows) -> output/"]
    end

    subgraph PreGate["1. Pre-Gate: Compilation, Verification & Token Issuance"]
        WC["WorkflowCompiler (core/compiler.py): 3-color DFS DAG Check + Policy + 6 Manifests"]
        EV["EvidenceVerifierRegistry + Pluggable EvidenceSigner (HMACKeyProvider): Freshness, Predicates, Watermarks & Key Revocation"]
        TK["issue_authorization_token(): Thread-Safe HMAC-SHA256 Single-Use Digest-Bound Token"]
    end

    subgraph ControlPlane["2. Two-Gate Control Plane & Storage (CoordinatorLedger)"]
        G1["Gate 1 Atomic Authorization: ClockAuthority, Manifest/Validity Mode, Anti-Smuggling Templates, 7-Field Revision Guard & Cap/Lot Reservation"]
        DB[("StorageBackend: SQLiteStorageEngine / PostgreSQL 15+ (17 Tables, 2 Immutability Triggers, 7 Indexes)")]
        G2["Gate 2 Guarded Dispatch-Claim: Atomic UNCLAIMED -> CLAIMED or STALE_BLOCKED (Releases Cap & Lot)"]
        COLLAB["Collaborators: CompensationController (If-Match 412), RetryController (E_min), CreditExposureManager & TelemetrySink"]
    end

    subgraph Boundary["3. Credential-Holding Gateway, AdapterRegistry & Participants"]
        GW["CredentialHoldingGateway (core/gateway.py): Immutable Rendered Bytes Only + Normalized 2xx / 4xx / UNKNOWN Finalization"]
        REG["AdapterRegistry & TransportPolicy: PaymentProcessorAdapter, HostLedgerAdapter, WorkItemAdapter, NotificationGatewayAdapter"]
        VER["Verification-Only Manifests: issuer_posting_authority & native_fenced_inventory_service"]
    end

    MENU --> WS
    FILES --- WS
    WS --> WC
    WC --> EV --> TK --> G1
    G1 --> DB --> G2
    COLLAB --- G1
    COLLAB --- DB
    G2 -- "CLAIMED" --> GW
    G2 -- "STALE_BLOCKED" --> DB
    GW --> REG
    REG -. "2xx ACCEPTED / 4xx VERIFIED_NO_EFFECT / Timeout UNKNOWN" .-> DB
    VER -. "Signed Evidence & Temporal Closure" .-> EV
```

See the [User Manual — System Architecture & Module Map](docs/USER_MANUAL.md#2-system-architecture--module-map) for the detailed internal pipeline diagram, formal Gate 1/Gate 2 contracts, and module breakdown.

---

## 3. Quickstart (Under 2 Minutes, Zero Credentials)

`rollback_control` requires only the Python standard library. No PostgreSQL, Redis, RabbitMQ, or cloud credentials are required to evaluate, simulate, or test the full state machine.

### Installation

Requires Python 3.12+ (tested across Python 3.12, 3.13, 3.14, and 3.15 on Linux, macOS, and Windows):

```bash
# 1. Clone repository
git clone https://github.com/rollback-control/rollback-control.git
cd rollback-control

# 2. Create and activate a local virtual environment
python3 -m venv .venv
source .venv/bin/activate  # On Windows PowerShell: .\.venv\Scripts\Activate.ps1

# 3. Install in editable mode (zero pip dependencies; add --no-build-isolation for fully offline installs)
pip install -e .
```

### Interactive Console Menu (Zero-Argument Launcher)

Running `rollback-control` (or `python -m rollback_control`, or double-clicking a packaged Windows `.exe` / macOS `.app`) with zero arguments opens the interactive console menu:

```text
================================================================================
ROLLBACK_CONTROL INTERACTIVE CONSOLE — v0.1.0a1
================================================================================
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
```

The interactive console remembers your initialized external workspace across sessions, prompts with a safe case-insensitive `(y/n)` warning before resetting an existing workspace, reloads and 4-layer validates all JSON edits live before each action, and auto-configures UTF-8 console output on Windows.

### CLI Workspace, Diagnostics & Scenario Commands

Every command can be invoked via the installed `rollback-control` script or `python -m rollback_control`:

```bash
# 1. (Optional) Initialize an external editable workspace (input/, output/, runtime.json)
rollback-control init --dir ./my_workspace/input --out-dir ./my_workspace/output
rollback-control validate-config

# 2. Run environment, active workspace, SQLite storage, 6-provider manifest & secret exposure diagnostics
rollback-control doctor

# 3. Run Executable Scenario Demonstrations (S01, S02, S14, S24) & Declarative Playbook (S05)
rollback-control demo --scenario S01 --mode mock --config src/rollback_control/defaults/configs/s01_dispute_overlap.json
rollback-control demo --scenario S01 --mode mock --config src/rollback_control/defaults/configs/s01_with_issuer_posting.json
rollback-control demo --scenario S02 --mode mock --config src/rollback_control/defaults/configs/s02_reassignment.json
rollback-control demo --scenario S14 --mode mock --config src/rollback_control/defaults/configs/s14_compensation.json
rollback-control demo --scenario S24 --mode mock --config src/rollback_control/defaults/configs/s24_stale_invalidation.json
rollback-control run  --workflow S05 --mode mock

# 4. Run acceptance verification suite (5/5 automated code checks + 3 governance gate reports; works from any directory after install)
rollback-control verify --suite acceptance

# 5. Run 5-factor ablation suite, baseline comparison, or all suites together
rollback-control verify --suite all
rollback-control benchmark
```

Optional global `--runtime <path/to/runtime.json>` targets a specific workspace, `--db <path.db>` persists all 17 SQLite audit tables to disk, and `--out <dir>` overrides the output directory (defaults to `<workspace>/output/` in workspace mode, or `runs/` in bundled-defaults mode). Each scenario `demo` / `run` writes to a distinct subdirectory (`<scenario>_<exec_id>_<ts>_<id>/`) containing pure `config.json` and the trace JSON with build-commit provenance so consecutive runs never overwrite prior evidence. See [Running Scenarios & Dynamic Inputs](docs/RUNNING_SCENARIOS.md) for the interactive menu guide, dynamic workspace setup, custom playbook authoring, and full configuration schema reference.

---

## 4. Python API Example

```python
from rollback_control.core.ledger import CoordinatorLedger

# Initialize the recovery coordinator (backed by in-memory SQLite by default)
coord = CoordinatorLedger()

tenant_id = "tenant_mkt"
exec_id = "exec_demo_01"
occ_id = "occ_refund_101"
params = {
    "payment_id": "pay_901",
    "amount": 400,
    "currency": "USD",
    "idempotency_key": "idemp_101"
}

# Initialize conserved-capacity credit exposure cap for the payment (fail-closed by default)
coord.exposure_manager.initialize_account("pay_901", max_allowable_credit=400, currency="USD", tenant_id=tenant_id)

# --- PRE-GATE: Issue Digest-Bound Single-Use Authorization Token ---
# Cryptographically binds tenant, execution, occurrence, operation, exact params,
# current 7-field revision vector, and expiry via canonical SHA-256 digest + HMAC.
token = coord.issue_authorization_token(
    tenant_id=tenant_id,
    exec_id=exec_id,
    occurrence_id=occ_id,
    participant_id="processor_pay_v1",
    op_name="refund",
    params=params,
    token_id="T_DEMO_01",
    expiry=100
)

# --- GATE 1: Atomic Authorization via Credential-Holding Gateway ---
# Validates token signature/bindings, capability manifest, validity mode, revisions,
# and creates or idempotently reuses an immutable outbox row keyed by (tenant, exec, occ_id).
auth_result = coord.gateway.authorize(
    tenant_id=tenant_id,
    exec_id=exec_id,
    token=token,
    occurrence_id=occ_id,
    participant_id="processor_pay_v1",
    op_name="refund",
    params=params,
    deadline=100
)
print("Gate 1 Status:", auth_result["status"])  # NEW_CREATED

# --- GATE 2: Guarded Dispatch-Claim ---
# Atomically re-checks monotonic clock deadline, full revision vector, satisfaction links,
# and continuing obligation/exposure state immediately prior to wire transmission.
claim_result = coord.gate2_claim(tenant_id, exec_id, occ_id)
print("Gate 2 Claimed:", claim_result["success"])  # True
print("Dispatch State:", claim_result["outbox_record"]["dispatch_state"])  # CLAIMED
```

See [examples/quickstart.py](examples/quickstart.py) for the runnable script.

---

## 5. Executable Demonstration Scenarios & Custom Playbooks

| Scenario | Core Failure Injected | Conventional Baseline Failure | `rollback_control` Execution | Invariant Preserved |
| :--- | :--- | :--- | :--- | :--- |
| **S01** (`dispute_overlap`) | Unconfirmed $400 platform refund times out while cardholder files $400 bank chargeback and worker restarts with a fresh token | Platform creates a duplicate outbox row / retries refund independently, crediting $1,200 on a $400 charge (300% exposure) | Reuses stable occurrence (`EXISTING_REUSED`); records authenticated dispute overlap ($800); withholds automatic retry; separates processor status/ARN (`821`) from optional `FINAL` issuer posting (`840`, `VERIFIER_ISSUER_POSTING_FINAL`); attempts post-posting completion notice and records mock recipient delivery count | Duplicate platform retry suppressed; $800 overlap retained; processor-only/$400 & `PROVISIONAL` block completion (`1` recipient delivery); verified `FINAL` issuer posting (€750 variant) resolves `PAYMENT_REFUND_OBLIGATION` and delivers completion (`2` deliveries) while `DISPUTE_MUTUAL_EXCLUSION` remains `ACTIVE` blocking further credit |
| **S02** (`s02_reassignment`) | Multi-resource offboarding reassignment fails partway; partial witness submitted and ops work item created | Partial observation or work-item receipt prematurely triggers reassignment completion notice | `ALL_SUBJECTS_MATCH` rejects partial witness; `VERIFIER_WORK_ITEM_HANDOFF` qualifies only `TPL_REASSIGNMENT_PENDING_V1`; completion blocked until native-fence tombstone (`VERIFIER_RESOURCE_REASSIGNMENT`) resolves original obligation | Zero premature completions; pending handoff carries verified ticket/owner; completion dispatched only after full verified temporal closure |
| **S14** (`s14_compensation`) | Rollback attempted on host account after intervening cleaning fee (-$50 deduction, v8 $\rightarrow$ v9) | Blind restore resets balance to $1,000, clobbering the cleaning fee ($50 lost update) | Sealed `PreDispatchInversePlan` executes conditional inverse (`If-Match: 8`), failing with `412`; `HOST_RECOVERY_OBLIGATION` transitions to `CONFLICT_BLOCKED`; verified repair ticket qualifies `TPL_HOST_ADJUSTMENT_PENDING_V1` | Cleaning fee preserved at $1,100 (v9); premature completion notification strictly blocked at Gate 1 (`BLOCKED_BY_ORIGINAL_OBLIGATION`) |
| **S24** (`s24_stale_invalidation`) | Pending notice queued at `auth_rev=3`; operator completes verified manual recovery (v9 $\rightarrow$ v10, $950) before delayed queue worker claims | Delayed queue worker sends stale "Adjustment Pending" message after recovery completed | Verified resolution transitions `HOST_RECOVERY_OBLIGATION` to `RESOLVED` and bumps `auth_revision` (v3 $\rightarrow$ v4); Gate 2 detects `REVISION_GUARD_FAILED` and transitions outbox row to `STALE_BLOCKED` | Stale notification permanently suppressed; exactly 0 ghost notices sent |
| **S05** (`s05_custom_playbook`) | Declarative JSON organization playbook (`input/workflows/s05_custom_playbook.json`): $500 refund timeout + bank dispute + early completion attempt + escalation ticket + `FINAL` issuer posting | Custom workflows require hand-coded orchestration glue that bypasses template/obligation guards | Executed end-to-end by `playbook_runner.py` (`rollback-control run --workflow S05`) through `CoordinatorLedger`, `EvidenceVerifierRegistry`, and `CredentialHoldingGateway` with zero Python code | Early completion blocked; qualified pending notice delivered; `FINAL` issuer posting resolves `PAYMENT_REFUND_OBLIGATION` and unlocks final completion |

For step-by-step scenario walkthroughs (with sequence diagrams for S01, S02, S14, and S24) see the [User Manual](docs/USER_MANUAL.md#3-handled-scenarios-walkthrough); for dynamic JSON input schemas and CLI options see [Running Scenarios & Dynamic Inputs](docs/RUNNING_SCENARIOS.md).

---

## 6. Empirical Verification & Ablations

Running `rollback-control verify --suite all` executes the **5-factor ablation suite** (`ABL-01`–`ABL-05` in `benchmarks/ablations.py`) and the **5-dimension conventional baseline comparison** (`benchmarks/comparison.py`) against an isolated `SimulatorGroundTruth` oracle, confirming **5/5 invariants preserved** (`0` duplicate remote effects, `0` stale dispatches, `0` lost updates vs. `5/5` defects when individual controls are bypassed).

See [User Manual — Verification, Ablations & Research Reproduction](docs/USER_MANUAL.md#6-verification-ablations--research-reproduction) for the complete ablation matrix and oracle-isolation protocol.

---

## 7. Project Layout

```
rollback-control/
├── src/rollback_control/           # Core library package (zero runtime dependencies)
│   ├── core/                       # WorkflowCompiler (3-color DFS DAG check), EvidenceVerifierRegistry, CoordinatorLedger, CredentialHoldingGateway, CompensationController, RetryController, ClockAuthority, EvidenceSigner, TelemetrySink & BoundedLRUCache
│   ├── adapters/                   # 6 declared provider capability manifests, AdapterRegistry, TransportPolicy & gateway-enforced provider adapters (payment_processor, host_ledger, work_item)
│   ├── storage/                    # Pluggable StorageBackend protocol, modular SQLiteStorageEngine (17 tables + 2 immutability triggers) & matching PostgreSQL 15+ DDL
│   ├── reconciliation/             # Conserved-capacity credit exposure ledger & consumable evidence lots
│   ├── scenarios/                  # S01, S02, S14, S24 executable scenarios, declarative playbook_runner (S05 & custom workflows) & typed JSON config validator
│   ├── simulation/                 # Isolated ground-truth evaluation oracle & fault simulator
│   ├── verification/               # Acceptance suite (5 automated code checks + 3 governance gates)
│   ├── benchmarks/                 # Conventional baseline comparison & 5-factor ablation engine
│   ├── defaults/                   # Canonical bundled configs/, policies/, templates/, manifests/, workflows/ (incl. s05_custom_playbook.json) & runtime.json
│   ├── runtime_config.py           # Dynamic workspace engine, cross-platform pointer persistence, init/repair & 4-layer config validator
│   ├── cli.py                      # Interactive console menu ([1-8, Q]) & CLI entrypoint (init, validate-config, doctor, demo, run, verify, benchmark, --runtime, --version)
│   └── __main__.py                 # python -m rollback_control support
├── packaging/                      # Standalone frozen binary entrypoint (entry.py) for Nuitka & PyInstaller (Windows .exe & macOS .app)
├── tests/                          # Automated test suite (132 tests across 18 modules)
│   ├── run_tests.py                # Standalone stdlib unittest runner (runs all 132 tests with zero third-party deps)
│   ├── test_acceptance_packaging.py# Installed-wheel empty-dir acceptance, metadata & provenance tests
│   ├── test_config_scenarios.py    # Dynamic JSON config validation, CLI, per-run preservation & FIG. 8 gating
│   ├── test_durable_concurrency.py # Disk crash recovery and atomic claim races
│   ├── test_dynamic_runtime_workspace.py # Dynamic workspace init/repair/reset, 4-layer validation, interactive menu, S05 playbooks & frozen binary paths
│   ├── test_evidence_authority.py  # Gate 1 & Gate 2 guard enforcement
│   ├── test_gateway_refund_outcomes.py # Gateway 2xx acceptance, 404 rejection + reservation release & 504/timeout UNKNOWN outcomes
│   ├── test_identity_uncertainty.py# Stable occurrence identity survival
│   ├── test_money_reconciliation.py# Credit exposure ledger, idempotent refund receipts & dispute overlap
│   ├── test_patent_claims_r7.py    # End-to-end compliance & adversarial I-01..I-14 regressions
│   ├── test_patent_claims_r7_hardening.py # Immutability triggers, recipient/lot/cap hardening (M1–M12)
│   ├── test_patent_claims_r7_p1_p11.py    # Restart durability, verifier & revision isolation (P1–P11)
│   ├── test_patent_r7_arch_audit_fixes.py # Audit remediation (Probes 1–9, secret hardening, PG DDL & atomicity)
│   ├── test_phase1_production_hardening.py# Durable watermarks, fail-closed freshness, atomic exposure mutators, SQLITE_BUSY retry & composite token PK
│   ├── test_phase2_service_safety.py      # StorageBackend protocol/factory, atomic compile/dispatch, concurrent sequence/token safety & bounded LRU caches
│   ├── test_phase3_security_clock_registry.py # Durable key revocation, 17-table DDL parity, pluggable EvidenceSigner, ClockAuthority & AdapterRegistry
│   ├── test_phase4_observability.py       # TelemetrySink metrics, structured JSON logging, redaction & fail-safe isolation
│   ├── test_phase5_architecture_dag_and_modularity.py # 3-color DFS DAG cycle detection & modular decomposition parity
│   └── test_s14_s24_scenarios.py   # End-to-end S14 & S24 scenario execution tests
├── docs/                           # Consolidated technical documentation
│   ├── USER_MANUAL.md              # Architecture, formal contracts, S01/S02/S14/S24 walkthroughs, configuration, adoption & verification
│   └── RUNNING_SCENARIOS.md        # CLI usage, dynamic JSON config schemas, experiments & test commands
├── examples/                       # Executable sample scripts
│   ├── quickstart.py               # Minimal signed-token two-gate walkthrough
│   ├── s14_demo.py                 # S14 conditional compensation demonstration
│   └── s24_demo.py                 # S24 stale invalidation demonstration
├── runs/                           # Trace logs and machine-readable execution fixtures
├── pyproject.toml                  # PEP 517/660 package specification
├── backend.py                      # Pure Python PEP 517/660 build backend (bundles LICENSE, NOTICE & build_provenance.json)
├── CITATION.cff                    # Academic citation metadata
├── CONTRIBUTING.md                 # Contributor guidelines and testing standards
├── LICENSE                         # MIT License
├── NOTICE                          # Copyright and attribution notice
└── SECURITY.md                     # Security policy and private vulnerability reporting
```

---

## 8. Documentation

* **[User Manual](docs/USER_MANUAL.md)** — Complete guide for external users, researchers, and platform engineers: end-to-end architecture diagram, formal Gate 1/Gate 2 contracts, step-by-step walkthroughs of all four scenarios (`S01`, `S02`, `S14`, `S24`), programmatic configuration (`StorageBackend`, `EvidenceSigner`, `ClockAuthority`, `AdapterRegistry`, `TelemetrySink`), 17-table schema & 6 capability manifests, enterprise adoption runbook, and research reproduction.
* **[Running Scenarios & Dynamic Inputs](docs/RUNNING_SCENARIOS.md)** — Interactive console menu (`[1–8, Q]`), dynamic workspaces (`init`, `validate-config`, `runtime.json`), declarative playbooks (`S05`), CLI reference, `src/rollback_control/defaults/configs/*.json` field schemas, persistent SQLite reruns, output artifacts, quick experiment recipes, and test/verification commands.
* **[Relational Schema & DDL](src/rollback_control/storage/schema.py)** — Authoritative SQLite and matching PostgreSQL 15+ DDL (17 tables, 2 immutability triggers, 7 secondary indexes).

---

## 9. Running the Test Suite

Run all unit, concurrency, hardening, configuration, and scenario tests with zero external test runners:

```bash
python tests/run_tests.py
```

Expected output:
```
Ran 132 tests in ~15s

OK
```

If optional dev tools are installed (`pip install pytest mypy ruff`), you can also run:

```bash
python -m pytest tests -v
python -m mypy src backend.py
python -m ruff check src tests backend.py
```

---

## 10. Security & Vulnerability Reporting

Please report security vulnerabilities and sensitive correctness defects through private disclosure channels as described in [SECURITY.md](SECURITY.md). Do not file public GitHub issues containing credentials, customer payment details, or non-public agreements.

---

## 11. Citation

If you use `rollback_control` in your research or systems work, please cite it using [CITATION.cff](CITATION.cff) or the following format:

```bibtex
@software{rollback_control_2026,
  author = {De, Nilotpal and Datta, Amit and Ghose, Rishu},
  title = {rollback\_control: A Distributed Recovery Controller with Retained Obligations and Two-Gate Authorization},
  year = {2026},
  version = {0.1.0a1},
  license = {MIT},
  url = {https://github.com/rollback-control/rollback-control}
}
```

---

## 12. License & Attribution

Distributed under the **MIT License**. See [LICENSE](LICENSE) and [NOTICE](NOTICE) for full terms.
