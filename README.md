# `rollback_control`

**A Distributed Recovery Controller with Retained Obligations and Two-Gate Authorization**

[![Release](https://img.shields.io/github/v/release/rollback-control/rollback-control?label=release&color=blue)](https://github.com/rollback-control/rollback-control/releases/latest)
[![Python](https://img.shields.io/badge/python-3.12%20%7C%203.13%20%7C%203.14%20%7C%203.15-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Acceptance](https://img.shields.io/badge/acceptance-5%2F5%20automated%20passing-brightgreen.svg)](docs/USER_MANUAL.md)
[![CI](https://github.com/rollback-control/rollback-control/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/rollback-control/rollback-control/actions/workflows/ci.yml)
[![Dependencies](https://img.shields.io/badge/core%20dependencies-zero%20(stdlib)%20%7C%20optional%20postgres%20%26%20mysql-informational.svg)](pyproject.toml)

---

## Quick Download for Business & External Users (No Python or Build Required)

If you want to run `rollback_control` on **Windows**, **Apple macOS** or **Linux** without installing Python or using developer tools, download the latest versioned release package directly from **[GitHub Releases (Latest)](https://github.com/rollback-control/rollback-control/releases/latest)** (automatically tagged with a new SemVer `vX.Y.Z` tag, rebuilt, and smoke-tested whenever a PR is approved and merged into `main`):

| Platform | Recommended Package (on [Latest Release](https://github.com/rollback-control/rollback-control/releases/latest)) | What's Inside & How to Launch |
| :--- | :--- | :--- |
| **Windows (64-bit)** | `rollback-control_vX.Y.Z-windows-x64-enterprise.zip` *(from [Latest Release](https://github.com/rollback-control/rollback-control/releases/latest))* | **All-in-one standalone package (no Python or drivers to install):** works offline with SQLite out of the box and includes built-in PostgreSQL 15+ & MySQL 8.0+ drivers for menu **[9]**. Right-click → **Extract All** → double-click `rollback-control_vX.Y.Z.exe` inside the extracted folder (keep the `_internal\` folder beside it; includes `USER_MANUAL.pdf`, `LICENSE.txt`, `NOTICE.txt`, and `THIRD_PARTY_LICENSES.txt`). See [Troubleshooting OS Security Prompts](#troubleshooting-windows-smart-app-control-smartscreen-macos-gatekeeper--linux) if blocked. |
| **Apple macOS (Apple Silicon M1/M2/M3/M4)** | `rollback-control_vX.Y.Z-macos-arm64-enterprise.dmg` *(or `.zip` from [Latest Release](https://github.com/rollback-control/rollback-control/releases/latest))* | **All-in-one standalone package (SQLite + PostgreSQL 15+ + MySQL 8.0+):** open the `.dmg` (or unzip), copy `rollback-control_vX.Y.Z.app` into a writable folder (e.g. `~/rollback-control/`), and double-click to launch the interactive menu (includes `USER_MANUAL.pdf`, `INSTALL_MACOS.txt`, `LICENSE.txt`, `NOTICE.txt`, and `THIRD_PARTY_LICENSES.txt`). |
| **Apple macOS (Intel MacBook)** | `rollback-control_vX.Y.Z-macos-x86_64-enterprise.dmg` *(or `.zip` from [Latest Release](https://github.com/rollback-control/rollback-control/releases/latest))* | Same all-in-one drag-and-launch steps as above for Intel-based MacBooks (pre-2021). *(If macOS Gatekeeper prompts on first launch, open **System Settings → Privacy & Security → Open Anyway**.)* |
| **Linux (64-bit x86_64)** | `rollback-control_vX.Y.Z-linux-x86_64-enterprise.tar.gz` *(from [Latest Release](https://github.com/rollback-control/rollback-control/releases/latest))* | **All-in-one standalone package (SQLite + PostgreSQL 15+ + MySQL 8.0+, no Python or drivers to install)** for Ubuntu 22.04+, Debian 12+, RHEL / AlmaLinux / Rocky Linux 9+ and other distributions with glibc 2.34 or newer. In a terminal run `tar -xzf rollback-control_vX.Y.Z-linux-x86_64-enterprise.tar.gz`, `cd rollback-control_vX.Y.Z` and `./rollback-control_vX.Y.Z` (keep the `_internal/` folder beside it; includes `USER_MANUAL.pdf`, `INSTALL_LINUX.txt`, `LICENSE.txt`, `NOTICE.txt`, and `THIRD_PARTY_LICENSES.txt`). See [Troubleshooting](#troubleshooting-windows-smart-app-control-smartscreen-macos-gatekeeper--linux) if it does not start. |
| **Python Package (Wheel / Sdist)** | `rollback_control-X.Y.Z-py3-none-any.whl` / `.tar.gz` *(from [Latest Release](https://github.com/rollback-control/rollback-control/releases/latest))* | Pure-MIT, zero-dependency Python package (`pip install rollback_control-X.Y.Z-py3-none-any.whl`; add `[db]` for PostgreSQL/MySQL drivers). |

> **Verify download integrity:** Compare against [`SHA256SUMS.txt`](https://github.com/rollback-control/rollback-control/releases/latest/download/SHA256SUMS.txt) published alongside every release.

---

## 1. Executive Overview

`rollback_control` coordinates distributed recovery, accountable repair handoffs, and inverse compensation across multi-participant refund, chargeback, resource reassignment, and rollback workflows.

In distributed marketplaces, fintech, and enterprise orchestration systems, traditional Saga orchestrators and standard Transactional Outbox patterns fail under concurrent faults, partial observations, and administrative intervention:

1. **Worker Crash & Ephemeral Token Resubmission:** Standard outboxes key dispatch records by ephemeral worker tokens. When a worker crashes after wire dispatch and restarts with a new token, a duplicate external transaction (e.g., a second $400 refund) is dispatched.
2. **Clobbered Concurrent Balance Updates:** When compensating an earlier account credit, blind state restoration clobbers intervening legitimate transactions (e.g., an intervening $50 cleaning fee deduction), causing material balance discrepancies.
3. **Ghost / Stale Wire Notifications:** A pending status notification ("Adjustment / Investigation Pending") is queued in an outbox. Before the delayed queue worker dispatches it, an operations engineer manually resolves the incident. A conventional queue worker dispatches the stale message anyway, misleading the customer or host.
4. **Dispute / Refund Exposure Races & Premature Completion:** A customer initiates a merchant refund while concurrently filing an issuer chargeback, or a workflow hands off a failed step to an ops work item. Without conserved-capacity accounting and separated obligations, systems either double-refund, exceed credit exposure caps, or treat receipt-only handoffs / processor status as final completion.

`rollback_control` provides a formal, crash-safe state machine backed by a pluggable **`StorageBackend`** — running **zero-dependency in-memory SQLite (`:memory:`) by default**, with seamless runtime switching to **local SQLite files**, **PostgreSQL 15+**, or **MySQL 8.0+ (InnoDB)** (20 tables including `run_traces`, 2 DB-level immutability triggers, and 9 secondary indexes across all three dialects) — paired with a dynamic organization workspace & declarative playbook engine (`runtime_config.py`, `playbook_runner.py`):

- **Dynamic Organization Workspaces, Interactive Console & Declarative Playbooks:** Zero-argument interactive console (`rollback-control` menu `[0–9, R, Q]`), self-healing external workspace scaffolding (`rollback-control init` creating editable `input/{configs,policies,templates,manifests,workflows}`, `output/`, and `runtime.json`), deterministic 4-tier config discovery (`CLI > --runtime > Workspace > Bundled Defaults`), 4-layer fail-closed validation (`rollback-control validate-config`) with SHA-256 provenance digests, standalone frozen binaries for **Windows (`.exe`)**, **Apple macOS (`.app`)** and **Linux (x86_64)** via `packaging/entry.py`, and code-free custom organization playbooks (`rollback-control run --workflow S05`).
- **Pluggable Multi-Database Persistence & TraceSink (`storage/`):** Zero-dependency `SQLiteStorageEngine` (`:memory:` default or persistent local `.db` file) plus production `PostgresStorageEngine` (`psycopg[binary,pool]`) and `MySQLStorageEngine` (`PyMySQL` + `DBUtils.PooledDB`) sharing deterministic `SELECT ... FOR UPDATE` lock ordering, fail-closed transaction rollback on Gate 1 denial (preventing leaked pending credit or lot reservations across all three engines), transient serialization/deadlock retries (`SQLSTATE 40001`/`40P01`, MySQL errno `1213`/`1205`), durable `run_traces` persistence, and CLI trace inspection (`rollback-control traces list|show|export`).
- **Workflow Graph Compilation & Manifest-Selected Evidence Verification:** `WorkflowCompiler` validates workflow graphs with 3-color DFS DAG cycle detection and compiles versioned policies and 7 declared provider capability manifests into scoped dependency obligations, a separately retained original-effect obligation, and policy-authorized repair alternatives — persisted together in a single atomic transaction (`atomic_persist_compiled_workflow`). `EvidenceVerifierRegistry` validates cryptographically signed evidence via a pluggable `EvidenceSigner` (`HMACKeyProvider` by default) against manifest-selected verifiers, fail-closed manifest freshness bounds (`strict_manifest_freshness=True` by default), finite predicate expression trees (`TYPED_EQUALITY`, `ENUMERATED_MEMBERSHIP`, `ALL_SUBJECTS_MATCH`), durable monotonic watermarks (`verifier_watermarks`), transaction-allocated unique observation sequences (`effect_evidence`), epoch-bumping key revocation (`trust_keys`), and temporal closure rules.
- **Two-Gate Atomic Authorization & Credential-Holding Gateway:** Separates logical authorization (Gate 1: thread-safe HMAC-signed digest-bound single-use token, capability manifest & validity-mode enforcement, anti-smuggling templates, 7-field revision vector check, fail-closed `ClockAuthority`, and stable `(tenant_id, execution_id, occurrence_id)` outbox persistence inside one atomic transaction) from wire-level dispatch eligibility (Gate 2: atomic `UNCLAIMED -> CLAIMED` or `STALE_BLOCKED` re-verification). `CredentialHoldingGateway` holds participant credentials outside the proposing boundary, routes through `AdapterRegistry` with manifest-validated `TransportPolicy` guardrails, records `DISPATCHED_PENDING` before transmission, transmits only committed immutable outbox bytes, and normalizes outcomes atomically via `atomic_mark_dispatched` with fail-safe `TelemetrySink` observability and redacted structured JSON logging.
- **Pre-Dispatch Immutable Inverse Plans & Retained Obligations:** `CompensationController` (`core/compensation.py`) seals a `PreDispatchInversePlan` before forward execution (protected by a DB immutability trigger across SQLite, PostgreSQL, and MySQL) and stores post-effect evidence separately. When conditional inverse compensation (`If-Match`) fails with `412 Precondition Failed`, the original-effect obligation is retained in `CONFLICT_BLOCKED`, while an atomically qualified `EdgeSatisfactionLink` authorizes only a constrained pending-status notice and strictly blocks completion notices.
- **Conserved-Capacity Credit Exposure Ledger, Consumable Evidence Lots & Retry Contracts:** Tracks `refund_pending`, `processor_refund_confirmed` (idempotent per-refund receipt deduplication in `processor_refund_confirmations`), `policy_counted_issuer_exposure`, and `retained_overlap_exposure` alongside consumable `evidence_lots` / `lot_allocations`. Tracks four orthogonal outbox states (`dispatch_state`, `remote_effect_state`, `recovery_state`, `outcome_state`); `RetryController` (`core/retry_controller.py`) permits automatic retry only within the conservative participant retention horizon $E_{\min} = t_0 + L / (1 + \rho)$ (or participant-enforced acceptance deadline) with no active dispute block or revision drift.
- **One Bank Credit, One Refund:** A `CUSTOMER_CREDIT` obligation closes only on `FINAL` issuer-posting evidence for the credit the caller expects (`expected_route` and/or `expected_credit_effect_id`), so a bank dispute credit of the same amount cannot close a refund. On SQLite, PostgreSQL and MySQL, a bank credit that already closed one refund cannot close another, even when both requests arrive at the same time. See [User Manual, section 10.2](docs/USER_MANUAL.md#102-financial-accounting-principles).
- **Exact Refund Amounts, No Guessing:** A refund closes only on a bank posting of exactly the instructed amount; a short or excess posting is refused, recorded in the `event_log` for review and never added to another. A credit named by its route alone is held while another refund of the same payment is open. The S05 playbook reads the instructed amount from the refund's stored outbox row, never from the posting. When the processor reports a refund's card-network reference (ARN) in a signed update that matches the dispatched refund, a bank posting carrying the same reference closes exactly that refund, even while another refund of the payment is open; a reference of another refund is refused and an unknown one is held.
- **Held-Credit Review Queue (Manual Close):** A genuine `FINAL` refund posting held for its amount, an ambiguous route or an unknown reference goes to a review queue (`held_credit_reviews`) instead of being lost. A refund leaves the queue only by signed reviewer approval (`credit_review_v1`, one key per reviewer): one reviewer for postings that add up exactly to the instructed amount, two different reviewers plus an outside reference and a recorded way of handling the difference for a short, excess or missing credit. A bank credit still closes only one refund, an approved review is final, and nothing closes automatically after a timeout. A genuine credit that arrives after its refund was closed is kept as a follow-up for finance to acknowledge, never dropped and never applied twice. `doctor` warns while reviews are open or have credits to acknowledge, and `reviews list` shows them. These rules are provisional pending supervisor confirmation.
- **Refunds Registered Before They Are Sent:** A credit named by route alone is also held while another refund of the payment was sent to the processor without a registered obligation, so a late-registered refund's credit cannot close the wrong refund. In strict mode (`require_registered_refund_obligation`, on in the S05 playbook) Gate 1 refuses a refund until its customer-credit obligation is registered.
- **Dispute Notices Protect the Payment, Not One Workflow:** A recorded dispute blocks new refunds and automatic retries of its payment, even if another execution recorded it or the notice arrived before the payment was registered. Several disputes are added up ($100 + $50 counts as $150), a repeated notice changes nothing, a corrected amount needs a newer signed sequence (so replaying an earlier notice cannot restore it), and registering a payment again (for example after a restart) keeps its dispute block and earlier refunds. The [User Manual](docs/USER_MANUAL.md#known-limits) has an example of each case.
- **No Closing Without Proof:** `register_obligation()` refuses to mark a refund, or any other obligation that needs proof, as `RESOLVED`. Only `DEPENDENCY_OBLIGATION` and `DISPUTE_RECONCILIATION` can be closed directly; every other type, including an unknown or misspelled one, needs proof. Sending a different type does not get around this, because the stored type is checked too, inside the saving transaction. The caller gets `UNVERIFIED_OBLIGATION_RESOLUTION_REJECTED`, and the "Completed" email stays blocked.

### Known Limits

These apply to code that calls the Python API, except where noted. The [User Manual](docs/USER_MANUAL.md#known-limits) explains them for users.

- **Bank dispute notices are not received automatically yet.** The core engine can check a notice, count the disputed amount and block further refunds, but there is no connection to a real payment processor; scenarios S01 and S05 simulate the notice. Until then, your own software must pass it to `record_authenticated_dispute_notification()`, with the same dispute ID and amount as the signed notice. There is also no action yet that lifts a payment's dispute block after the dispute ends.
- **Register a refund as `CUSTOMER_CREDIT`.** If it is only ever registered as `DEPENDENCY_OBLIGATION` or `DISPUTE_RECONCILIATION`, the controller cannot know that it is a refund: it can be closed without bank proof, which also allows the "Completed" email. Registering it again as `CUSTOMER_CREDIT` corrects the type and reopens it if it was closed. Any other wrong type, such as a misspelled one, keeps the refund open and cannot be corrected: its real bank credit is refused with `OBLIGATION_TYPE_NOT_CUSTOMER_CREDIT`, so register the refund under a new obligation ID. In a playbook, a wrong or missing type stops the refund before it is sent (`REFUND_OBLIGATION_NOT_REGISTERED`), and the email stays blocked. The run still reports `status: PASSED` and exit code 0, because that status means every step of the playbook ran, not that the refund was sent or closed; check each step's `authorized` and `outcome` and the trace's `final_original_obligation_state`.
- **Do not reuse a dispute's obligation ID for a refund.** Registering a `DISPUTE_RECONCILIATION` obligation again as `CUSTOMER_CREDIT` changes its type, so it can stop blocking new refunds while the dispute is still open.
- **Name every refund that a "Completed" email covers.** Only the obligations in `blocking_obligation_id` can block it. Separate several IDs with commas.
- **Evidence saved by older releases may not record which refund it closed.** Its `resource_scope` then has no `obligation_id`. Reuse of such a bank credit is refused in another execution, but not detected within the same one.
- **Strict refund registration is off by default.** Outside the S05 playbook, Gate 1 still sends a refund that has no registered `CUSTOMER_CREDIT` obligation; a credit named by route alone is then held instead of closing another refund, but nothing stops the refund itself. If you confirm refunds by bank posting, create `CoordinatorLedger(require_registered_refund_obligation=True)` and register each refund's obligation before sending it.
- **The held-credit review rules are provisional.** Who may approve a held credit, and how many reviewers each reason needs, are awaiting supervisor confirmation. The controller does not yet stop the person who issued a refund from approving it (it does not record who issued it), and open reviews have no escalation deadline.
- **A custom storage backend must apply the refund rules itself.** See the comment above `persist_obligation()` in `src/rollback_control/storage/protocol.py`.
- **The automated tests check the PostgreSQL and MySQL refund rules on emulated connections.** Races between parallel workers on real servers are covered only by the manual [`tests/live_database_checks.py`](tests/live_database_checks.py).

---

## 2. Architecture Overview

`rollback_control` pairs a **Dynamic Organization Workspace & Interactive CLI Layer** (`cli.py`, `runtime_config.py`, `scenarios/playbook_runner.py`) with a strict **Compile $\rightarrow$ Verify $\rightarrow$ Gate 1 (Atomic Authorization) $\rightarrow$ Durable Outbox $\rightarrow$ Gate 2 (Guarded Dispatch-Claim) $\rightarrow$ `CredentialHoldingGateway` $\rightarrow$ `AdapterRegistry`** control plane, backed by a pluggable **`StorageBackend`** (20 tables including `run_traces`, 2 DB immutability triggers, 9 secondary indexes across SQLite, PostgreSQL 15+, and MySQL 8.0+ InnoDB), fail-closed `ClockAuthority`, pluggable `EvidenceSigner`, and fail-safe `TelemetrySink`.

```mermaid
flowchart TD
    subgraph Entry["0. Entrypoints, Dynamic Workspace & Storage Config"]
        MENU["Interactive Console Menu [0-9, R, Q] & CLI (cli.py) / Standalone Binary (packaging/entry.py)"]
        WS["Dynamic Workspace Engine (runtime_config.py): 4-Tier Discovery, 4-Layer Validator & 3-Tier Secret Ladder"]
        FILES["Editable Workspace: runtime.json (paths + storage) & input/ (configs, policies, templates, manifests, workflows)"]
    end

    subgraph PreGate["1. Pre-Gate: Compilation, Verification & Token Issuance"]
        WC["WorkflowCompiler (core/compiler.py): 3-color DFS DAG Check + Policy + 6 Manifests"]
        EV["EvidenceVerifierRegistry + Pluggable EvidenceSigner (HMACKeyProvider): Freshness, Predicates, Watermarks & Key Revocation"]
        TK["issue_authorization_token(): Thread-Safe HMAC-SHA256 Single-Use Digest-Bound Token"]
    end

    subgraph ControlPlane["2. Two-Gate Control Plane, Multi-DB Storage & TraceSink (CoordinatorLedger)"]
        G1["Gate 1 Atomic Authorization: ClockAuthority, Manifest/Validity Mode, Anti-Smuggling Templates, 7-Field Revision Guard & Cap/Lot Reservation"]
        DB[("Pluggable StorageBackend (create_storage_engine)<br/>SQLite (:memory: / file) | PostgreSQL 15+ | MySQL 8.0+ InnoDB<br/>20 Tables (incl. run_traces), 2 Immutability Triggers, 9 Indexes")]
        G2["Gate 2 Guarded Dispatch-Claim: Atomic UNCLAIMED -> CLAIMED or STALE_BLOCKED (Releases Cap & Lot)"]
        COLLAB["Collaborators: CompensationController (If-Match 412), RetryController (E_min), CreditExposureManager & TelemetrySink"]
        TS["TraceSink (auto | db | disk | both): output/<run_id>/ JSON and/or DB run_traces table"]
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
    DB --- TS
    G2 -- "CLAIMED" --> GW
    G2 -- "STALE_BLOCKED" --> DB
    GW --> REG
    REG -. "2xx ACCEPTED / 4xx VERIFIED_NO_EFFECT / Timeout UNKNOWN" .-> DB
    VER -. "Signed Evidence & Temporal Closure" .-> EV
```

See the [User Manual](docs/USER_MANUAL.md) for formal Gate 1/Gate 2 contracts, step-by-step scenario sequence diagrams, and production adoption runbooks.

---

## 3. New Developer Environment Setup & Quickstart

### Prerequisites
- **Python 3.12+** (package metadata declares 3.12–3.15; CI runs the full test suite on Python 3.12 and 3.13 on **Linux**, **Windows** and **Apple macOS**, and every release build is clean-room smoke-tested on **Windows**, **Apple macOS** Intel/Apple Silicon and **Linux** x86_64)
- **Zero required third-party dependencies** for core offline/in-memory SQLite execution (`backend.py` is a self-contained PEP 517/660 build backend)
- **Optional (only if connecting to a live external DB):** A reachable PostgreSQL 15+ or MySQL 8.0+ server (local install, Docker, or cloud service) + optional driver extras

### Step 1: Clone & Create a Local Virtual Environment

**Windows PowerShell:**
```powershell
git clone https://github.com/rollback-control/rollback-control.git
cd rollback-control

# Create & activate virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# Core install (zero pip dependencies; add --no-build-isolation for offline environments)
pip install --no-build-isolation -e .

# Optional: install developer test/lint/type-check tools
pip install pytest mypy ruff

# Optional: install PostgreSQL and/or MySQL drivers (only needed if connecting to those DBs)
pip install "psycopg[binary,pool]>=3.2.0"                         # PostgreSQL 15+
pip install "pymysql>=1.1.0" "cryptography>=42.0.0" "dbutils>=3.1.0"  # MySQL 8.0+
```

**Apple macOS / Linux (`zsh` / `bash`):**
```bash
git clone https://github.com/rollback-control/rollback-control.git
cd rollback-control

# Create & activate virtual environment
python3 -m venv .venv
source .venv/bin/activate

# Core install (zero pip dependencies; add --no-build-isolation for offline environments)
pip install --no-build-isolation -e .

# Optional: install developer test/lint/type-check tools
pip install pytest mypy ruff

# Optional: install PostgreSQL and/or MySQL drivers (prebuilt wheels work on Intel & Apple Silicon)
pip install "psycopg[binary,pool]>=3.2.0"
pip install "pymysql>=1.1.0" "cryptography>=42.0.0" "dbutils>=3.1.0"
```

> **Note on `backend.py` & Optional Extras:** `pyproject.toml` declares `[postgres]`, `[mysql]`, `[db]`, `[dev]`, and `[sim]` extras, and `backend.py` emits standard `Provides-Extra` / `Requires-Dist` metadata for them (keeping core `dependencies` empty). In offline environments without a package index or wheelhouse, install optional packages directly from local wheels or use `pip install ...` as shown above.

### Step 2: Verify Setup & Run First Health Check

```bash
# Check installed version
python -m rollback_control --version

# Validate repo-root runtime.json + input/* across all 4 fail-closed layers
python -m rollback_control validate-config

# Run environment, active workspace, storage (20 tables), 6-provider manifest & secret audit
python -m rollback_control doctor
```

> **Windows Notes:**
> - `rollback_control.cli` automatically reconfigures `stdout`/`stderr` to UTF-8 on Windows consoles (`_ensure_utf8_streams()`), so Unicode symbols render cleanly without setting `$env:PYTHONIOENCODING`.
> - If Windows Application Control blocks `.venv\Scripts\rollback-control.exe` shims, invoke commands with `python -m rollback_control ...` (and `python -m pytest ...`, `python -m mypy ...`, `python -m ruff ...`).

### Step 3: IDE Developer Mode vs. External User Mode

- **IDE Developer Mode (repo root):** When running from the repository root (`rollback-control/`), `rollback_control` automatically discovers your own gitignored `runtime.local.json` if it exists, otherwise the shared repo-root `runtime.json` (which defaults to `"backend": "memory"` and `"trace_sink": "auto"`) and `input/configs/`.
  - Generated outputs under `output/` (other than `output/.gitkeep`) are automatically ignored by `.gitignore` so local runs never dirty Git.
  - To test PostgreSQL or MySQL locally from your IDE without editing tracked `runtime.json`, use menu `[9]`: in a source checkout it creates `runtime.local.json`, saves your settings there and uses them automatically from then on. Alternatively set `ROLLBACK_CONTROL_DB_PASSWORD_MYSQL` / `ROLLBACK_CONTROL_DB_PASSWORD_POSTGRESQL` (or the shared `ROLLBACK_CONTROL_DB_PASSWORD`, or a full `ROLLBACK_CONTROL_DB_DSN`) in your IDE Run Configuration (or a gitignored `.env` file). CI rejects a repo-root `runtime.json` that differs from the defaults (`python packaging/check_runtime_defaults.py`).
- **External User / Standalone Binary Mode:** Once installed (wheel) or packaged via `packaging/entry.py` (Nuitka / PyInstaller for Windows `.exe`, Apple macOS `.app` or a Linux executable), `rollback-control` runs from **any folder**, auto-bootstraps editable `input/`, `output/`, and `runtime.json`, and remembers the user's workspace across sessions.

### Building & Regenerating Standalone Executables (Windows `.exe`, Apple macOS `.dmg` & Linux `.tar.gz`)

> **Important:** Do **not** copy `.venv\Scripts\rollback-control.exe` (Windows) or `.venv/bin/rollback-control` (macOS / Linux) for external users — those are tiny local `pip` launcher shims hardcoded to your machine's `.venv` Python path. Always build a self-contained frozen binary using the steps below.

#### Option A — Windows Standalone `.exe` (Build & Regenerate on Windows)

Whenever you update source code (`src/rollback_control/`), bundled defaults (`src/rollback_control/defaults/`), scenarios, policies, or workflows and want to **build or regenerate** a standalone Windows `.exe` for external users (who have no Python environment):

1. **Run standard developer verification checks** from the repository root:
   ```powershell
   .\.venv\Scripts\python.exe -m pytest tests -v
   .\.venv\Scripts\python.exe -m ruff check src tests backend.py packaging
   .\.venv\Scripts\python.exe -m mypy src backend.py packaging
   .\.venv\Scripts\python.exe -m rollback_control validate-config
   ```
2. **Build or regenerate the standalone `.exe`** using [packaging/build_windows_exe.ps1](packaging/build_windows_exe.ps1) (automatically uses an isolated temporary build virtualenv in `%TEMP%` so your developer `.venv`, editable install, and IDE are never modified):
   ```powershell
   # Offline SQLite profile (validates S01, S02, S14, S24, S05, doctor, validate-config, verify --suite all, benchmark)
   powershell -NoProfile -ExecutionPolicy Bypass -File packaging\build_windows_exe.ps1 -Profile offline -ExeName rollback-control_v1.0

   # Fast offline rebuild after subsequent code edits (reuses the temporary %TEMP% build venv without re-downloading PyInstaller)
   powershell -NoProfile -ExecutionPolicy Bypass -File packaging\build_windows_exe.ps1 -Profile offline -ExeName rollback-control_v1.0 -ReuseBuildVenv -SkipInstallDeps

   # Enterprise profile (adds built-in PostgreSQL & MySQL drivers for Menu [9])
   powershell -NoProfile -ExecutionPolicy Bypass -File packaging\build_windows_exe.ps1 -Profile enterprise -ExeName rollback-control_v1.0
   ```
   *(Pass a new `-ExeName` such as `rollback-control_v1.1` for future releases, `-PythonExe <path>` to target a specific Python 3.12+ interpreter, or `-SkipSmokeTest` to skip clean-room validation.)*
3. **What the Windows build script verifies automatically:**
   - Installs `rollback_control` non-editably into `%TEMP%\rollback_control_build_venv_<profile>` and bundles `rollback_control.defaults` plus full `dist-info` metadata (`licenses/LICENSE`, `licenses/NOTICE`, `entry_points.txt`, `build_provenance.json`).
   - Compiles the standalone `--onedir` bundle (`rollback-control_v1.0.exe` + `_internal\`) into gitignored `dist\` (intermediate build files stay in gitignored `build\`).
   - Extracts the generated `.zip` into an isolated `%TEMP%` folder with Python stripped from `PATH` and runs a clean-room smoke test (`--version`, `doctor`, `validate-config`, `S01`, `S02`, `S14`, `S24`, `S05`, and `verify --suite all`, verifying `5/5` automated code checks and Gate 6 MIT license validation).
4. **Share the generated output from `dist\` (gitignored):**
   - `dist\rollback-control_v1.0-windows-x64-<profile>.zip` — **shareable Windows release bundle** containing `rollback-control_v1.0.exe`, `_internal\`, `LICENSE.txt` (from [LICENSE](LICENSE)), `NOTICE.txt` (from [NOTICE](NOTICE)), rendered `USER_MANUAL.pdf` (from [docs/USER_MANUAL.md](docs/USER_MANUAL.md)), and (for `enterprise`) `THIRD_PARTY_LICENSES.txt`.
   - `dist\SHA256SUMS.txt` — SHA-256 integrity checksum for the shareable ZIP archive.
   - *(Tip: If testing the extracted bundle manually on your own machine, extract the ZIP into a separate empty folder outside this repository and keep `_internal\` beside the `.exe` so it auto-bootstraps a clean external workspace instead of reading repo-root `./runtime.json`.)*

#### Option B — Apple macOS Standalone `.dmg` (Build & Regenerate on an Apple MacBook)

> **Platform requirement:** Because PyInstaller/Nuitka freeze the host OS runtime and `.dmg` creation uses Apple's native `hdiutil` / `codesign`, macOS `.dmg` builds must run on **macOS** (either an Apple MacBook or Option C below via GitHub Actions — never on Windows).

Whenever you update the codebase and want to **build or regenerate** a standalone macOS `.dmg` on an Apple MacBook (Apple Silicon `arm64` or Intel `x86_64`):

1. **Run standard developer verification checks** from the repository root:
   ```bash
   .venv/bin/python -m pytest tests -v
   .venv/bin/python -m ruff check src tests backend.py packaging
   .venv/bin/python -m mypy src backend.py packaging
   .venv/bin/python -m rollback_control validate-config
   ```
2. **Build or regenerate the standalone `.app` & `.dmg`** using [packaging/build_macos_dmg.sh](packaging/build_macos_dmg.sh) (automatically uses an isolated temporary build virtualenv in `/tmp` so your developer `.venv`, editable install, and IDE are never modified):
   ```bash
   # Offline SQLite profile (builds native arm64 on Apple Silicon or x86_64 on Intel Mac)
   bash packaging/build_macos_dmg.sh --profile offline --app-name rollback-control_v1.0

   # Fast offline rebuild after subsequent code edits (reuses the temporary /tmp build venv without re-downloading PyInstaller)
   bash packaging/build_macos_dmg.sh --profile offline --app-name rollback-control_v1.0 --reuse-build-venv --skip-install-deps

   # Enterprise profile (adds built-in PostgreSQL & MySQL drivers for Menu [9])
   bash packaging/build_macos_dmg.sh --profile enterprise --app-name rollback-control_v1.0

   # Optional: signed release build with an Apple Developer ID Application certificate
   bash packaging/build_macos_dmg.sh --profile offline --app-name rollback-control_v1.0 --codesign-identity "Developer ID Application: Your Org (TEAMID)"
   ```
   *(Pass `--app-name rollback-control_v1.1` for future releases, `--python /path/to/python3` for a specific Python 3.12+ interpreter, `--target-arch universal2` when using a universal2 Python.org build for offline SQLite, or `--skip-smoke-test` to skip clean-room validation.)*
3. **What the macOS build script verifies automatically:**
   - Installs `rollback_control` non-editably into `/tmp/rollback_control_build_venv_<profile>` and bundles `rollback_control.defaults` plus full `dist-info` metadata (`licenses/LICENSE`, `licenses/NOTICE`, `entry_points.txt`, `build_provenance.json`).
   - Assembles `dist/rollback-control_v1.0.app` with a Finder-aware launcher wrapper (`Contents/MacOS/rollback-control_v1.0`) so double-clicking in Finder opens macOS **Terminal.app** with the interactive `[0–9, R, Q]` console menu, while running from Terminal executes the bundled Mach-O CLI (`Contents/MacOS/rollback-control_v1.0-cli`) directly in-place and preserves `_unwrap_macos_app_bundle_dir()`.
   - Verifies the compiled Mach-O architecture with `lipo -info`, strips extended attributes (`xattr -c`) from staged docs, signs the `.app` (ad-hoc `-` by default for Apple Silicon compatibility, or Developer ID with hardened runtime if `--codesign-identity` is supplied), packages the compressed read-only UDZO `.dmg` via `hdiutil`, and builds a clean `.zip` via `ditto -c -k --norsrc --noextattr` (verified fail-closed to contain zero `__MACOSX/` or `._*` entries).
   - Mounts the generated `.dmg` (and extracts the `.zip`), verifies `codesign --verify --deep --strict`, copies `rollback-control_v1.0.app` to an isolated `/tmp` directory with Python stripped from `PATH`, and runs a full clean-room smoke test (`--version`, `doctor`, `validate-config`, `S01`, `S02`, `S14`, `S24`, `S05`, and `verify --suite all`, verifying `5/5` automated code checks, `.app` workspace unwrapping, and Gate 6 MIT license validation).
4. **Share the generated output from `dist/` (gitignored):**
   - `dist/rollback-control_v1.0-macos-<arch>-<profile>.dmg` — **recommended shareable disk image** containing `rollback-control_v1.0.app`, `LICENSE.txt` (from [LICENSE](LICENSE)), `NOTICE.txt` (from [NOTICE](NOTICE)), rendered `USER_MANUAL.pdf` (from [docs/USER_MANUAL.md](docs/USER_MANUAL.md)), and `INSTALL_MACOS.txt`.
   - `dist/rollback-control_v1.0-macos-<arch>-<profile>.zip` — shareable macOS archive (built via `ditto -c -k --norsrc --noextattr` to preserve `.app` execute bits and signatures with zero `__MACOSX/` clutter) with the same contents as the `.dmg`.
   - `dist/SHA256SUMS-macos.txt` — SHA-256 integrity checksums for both the `.dmg` and `.zip`.
   - *(External user note: Drag `rollback-control_v1.0.app` out of the mounted `.dmg` into a writable folder such as `~/rollback-control/` before launching so editable `input/` and `output/` appear right beside the app. For unsigned pilot builds on macOS, approve the first launch in **System Settings → Privacy & Security → Open Anyway**, or run `xattr -dr com.apple.quarantine rollback-control_v1.0.app`. For zero-prompt public distribution, sign with Developer ID and notarize via `xcrun notarytool submit` + `xcrun stapler staple`.)*

#### Linux Standalone `.tar.gz` (Build on Linux)

```bash
bash packaging/build_linux.sh --profile enterprise --app-name rollback-control_v1.0
```

[packaging/build_linux.sh](packaging/build_linux.sh) builds in a temporary virtualenv, runs the same clean-room smoke test as the other platforms and writes `dist/rollback-control_v1.0-linux-<arch>-<profile>.tar.gz` plus `dist/SHA256SUMS-linux.txt`. A package built with your distribution's own Python runs only on distributions with the same or a newer glibc; the release workflow uses uv's portable Python (`--python "$(uv python find 3.13)"`) so the published package also runs on older ones.

To check any packaged executable (Windows, macOS or Linux) against live servers, run [packaging/smoke_test_databases.sh](packaging/smoke_test_databases.sh) with `POSTGRES_DSN` and `MYSQL_DSN` set to **disposable** databases.

#### Option C — Automated Cross-Platform Builds & GitHub Releases (Auto-Publish on PR Merge to `main`)

[.github/workflows/build-binaries.yml](.github/workflows/build-binaries.yml) runs **automatically whenever any PR is merged into `main`** (as well as on `v*` tag pushes or manually via **Actions → Build & Publish Standalone Binaries → Run workflow**):
- Runs **`windows-latest`** (`packaging/build_windows_exe.ps1`) in parallel with a single **`macos-26`** Apple Silicon runner (`.github/actions/build-macos-release`) that builds Apple Silicon `arm64` (fail-closed) followed by Intel `x86_64` via Rosetta 2 (`packaging/build_macos_dmg.sh --target-arch x86_64`, graceful degradation) — with one automatic retry on **`macos-15`** via `.github/workflows/macos-runner-recovery.yml` if GitHub supplies no `macos-26` runner — to build the unified standalone `enterprise` edition (SQLite + PostgreSQL 15+ + MySQL 8.0+ drivers built in, plus generated `THIRD_PARTY_LICENSES.txt`). The clean-room smoke test fails the build unless `doctor` inside the packaged app reports `[PASS] Database Drivers: PostgreSQL ready ... | MySQL ready ...`. (Manual workflow runs can still select `offline` for a SQLite-only MIT build or `both`, and can pick the macOS runner pool.)
- Runs **`ubuntu-latest`** (`packaging/build_linux.sh`) for the Linux `x86_64` package, then runs that packaged executable inside clean AlmaLinux 9, Debian 12 and Ubuntu 22.04 containers against live PostgreSQL 15 and MySQL 8.0 servers (`packaging/smoke_test_databases.sh`). A failure on Linux blocks the release, as on Windows and macOS `arm64`.
- Executes the full clean-room smoke test on every target OS, verifies a unified `SHA256SUMS.txt` fail-closed, and **automatically publishes the packages to [GitHub Releases](https://github.com/rollback-control/rollback-control/releases)** (every PR merge to `main` and every `v*` tag creates a new immutable versioned release `vX.Y.Z` containing the unified standalone binaries plus the pure-MIT Python `.whl`/`.tar.gz`; an optional `offline`-only manual run publishes a separate `vX.Y.Z-offline` release; published releases are never re-uploaded, so their download counts are preserved; the newest version is always at [`/releases/latest`](https://github.com/rollback-control/rollback-control/releases/latest)) — no manual local build, MacBook, or GitHub login required for external users.
- Also retains per-platform build archives under **GitHub → Actions → (workflow run) → Artifacts** for 90 days.

**Manual PyInstaller / Nuitka builds (Windows & Apple macOS `.app`):** See [packaging/entry.py](packaging/entry.py) for exact manual Offline and Enterprise commands (including dynamic `importlib` DB driver flags for `psycopg`, `psycopg_binary`, `psycopg_pool`, `pymysql`, `dbutils`, and `cryptography`).

- **Binary redistribution licensing:** Always distribute [LICENSE](LICENSE) and [NOTICE](NOTICE) alongside standalone executables and `.dmg` images (required by the MIT License), and review third-party notices in [NOTICE](NOTICE) (including `psycopg` LGPL-3.0, `cryptography` Apache-2.0 / BSD-3-Clause and the native libraries inside `psycopg-binary`) when bundling `.[db]` enterprise binaries. Enterprise packages also ship `THIRD_PARTY_LICENSES.txt`, generated at build time by [packaging/third_party_licenses.py](packaging/third_party_licenses.py) from the exact driver versions bundled (full license texts, LGPL source and replacement notice, plus the texts the wheels do not ship, kept in [packaging/licenses/](packaging/licenses/): GPL-3.0, LGPL-2.1, libpq, Python, and the Kerberos, OpenLDAP, Cyrus SASL and libcom_err libraries inside `psycopg-binary`).

#### Troubleshooting: Windows Smart App Control, SmartScreen, macOS Gatekeeper & Linux

> **Security & Integrity Assurance (No Malicious Code / Virus):** `rollback_control` is 100% open-source (MIT License) with zero required third-party dependencies in its core runtime, and every release package is compiled directly from this public repository on GitHub-hosted CI runners ([.github/workflows/build-binaries.yml](.github/workflows/build-binaries.yml)). Because release executables are currently **unsigned** (no paid Authenticode or Apple Developer ID certificate yet), Windows and macOS display an "unrecognized / unverified developer" warning by default — this is a standard OS policy for unsigned open-source binaries, **not** a malware detection. Linux normally shows no such warning.
>
> **Always verify the SHA-256 checksum** against the official [`SHA256SUMS.txt`](https://github.com/rollback-control/rollback-control/releases/latest/download/SHA256SUMS.txt) before approving any downloaded executable:
> ```powershell
> # Windows PowerShell
> Get-FileHash .\rollback-control_vX.Y.Z-windows-x64-enterprise.zip -Algorithm SHA256
> ```
> ```bash
> # macOS Terminal (Apple Silicon; use -x86_64- for Intel MacBooks)
> shasum -a 256 rollback-control_vX.Y.Z-macos-arm64-enterprise.dmg
> ```
> ```bash
> # Linux terminal
> sha256sum rollback-control_vX.Y.Z-linux-x86_64-enterprise.tar.gz
> ```

**1. Windows Defender SmartScreen ("Windows protected your PC")**
- Click **More info** → **Run anyway** (only required once for a newly downloaded archive).
- Alternatively, after verifying the SHA-256 checksum, unblock the downloaded `.zip` **before** extracting so Windows does not propagate the Mark-of-the-Web (`Zone.Identifier`) stream to the extracted files:
  - **GUI:** Right-click the `.zip` → **Properties** → check **Unblock** → **Apply** → **OK**, then right-click → **Extract All**.
  - **PowerShell:**
    ```powershell
    Unblock-File -Path .\rollback-control_vX.Y.Z-windows-x64-enterprise.zip
    Expand-Archive -Path .\rollback-control_vX.Y.Z-windows-x64-enterprise.zip -DestinationPath .\rollback-control
    .\rollback-control\rollback-control_vX.Y.Z.exe
    ```
- Keep the extracted `_internal\` folder in the same directory as `rollback-control_vX.Y.Z.exe`.

**2. Windows 11 Smart App Control ("Smart App Control blocked an app that may be unsafe")**
- Unlike SmartScreen, Windows 11 **Smart App Control** hard-blocks unsigned executables with **no "Run anyway" button** and no per-app allowlist.
- **Recommended ways to run locally (without turning off Smart App Control):**
  - **Option 1 — Install the official Python wheel from the same GitHub Release** (executes under your signed Python 3.12+ interpreter, never blocked by Smart App Control):
    ```powershell
    pip install rollback_control-X.Y.Z-py3-none-any.whl
    # Or with PostgreSQL & MySQL drivers:
    pip install "rollback_control-X.Y.Z-py3-none-any.whl[db]"
    rollback-control
    ```
  - **Option 2 — Build the Windows bundle locally from source** (locally compiled binaries have no internet Mark-of-the-Web tag):
    ```powershell
    powershell -NoProfile -ExecutionPolicy Bypass -File packaging\build_windows_exe.ps1 -Profile enterprise
    ```
  - *(Note: Turning off Smart App Control in **Windows Security → App & browser control → Smart App Control settings** is a one-way change on consumer Windows 11 that cannot be re-enabled without resetting Windows; prefer Option 1 or Option 2 above.)*

**3. Apple macOS Gatekeeper ("cannot be opened because the developer cannot be verified")**
- First copy `rollback-control_vX.Y.Z.app` out of the mounted `.dmg` (or extracted `.zip`) into a writable folder such as `~/rollback-control/`.
- **GUI fix:** Hold **Control**, click `rollback-control_vX.Y.Z.app` in Finder → **Open** → **Open** (or open **System Settings → Privacy & Security → Security → Open Anyway**).
- **Terminal fix** (after verifying the SHA-256 checksum above, remove the downloaded quarantine attribute):
  ```bash
  xattr -dr com.apple.quarantine ~/rollback-control/rollback-control_vX.Y.Z.app
  ```
- **Alternatives:** Install the pure-Python wheel (`pip install "rollback_control-X.Y.Z-py3-none-any.whl[db]"`) or build locally on your Mac via `bash packaging/build_macos_dmg.sh --profile enterprise`.

**4. Linux ("Permission denied", "GLIBC not found" or "Exec format error")**
- **Permission denied:** extract with `tar -xzf` (keeps the execute permission) or run `chmod +x ./rollback-control_vX.Y.Z`. If it persists, the folder is on a drive mounted `noexec` (often `/tmp`, USB sticks or network shares); move it to your home folder.
- **`GLIBC_2.34' not found`, or the MySQL driver does not load:** the distribution is older than Ubuntu 22.04, Debian 12 or RHEL / AlmaLinux / Rocky Linux 9 (check with `ldd --version`).
- **Exec format error:** the computer is not `x86_64` (check with `uname -m`). Alpine Linux (musl) reports `not found` instead.
- **Failed to load Python shared library:** keep the `_internal/` folder beside the executable.
- **Alternative for ARM, Alpine and older distributions:** install the Python wheel in a virtual environment (Python 3.12+):
  ```bash
  python3 -m venv ~/rollback-control-env
  ~/rollback-control-env/bin/pip install "rollback_control-X.Y.Z-py3-none-any.whl[db]"
  ~/rollback-control-env/bin/rollback-control
  ```
- More symptoms: [Linux Tips](docs/USER_MANUAL.md#linux-tips) in the User Manual.

---

## 4. Interactive Console Menu (Zero-Argument Launcher)

Running `rollback-control` (or `python -m rollback_control`, double-clicking a packaged Windows `.exe` / macOS `.app`, or starting the packaged Linux executable in a terminal) with **zero arguments** in an interactive terminal opens the guided console menu:

```text
================================================================================
ROLLBACK_CONTROL INTERACTIVE CONSOLE — vX.Y.Z
================================================================================
[WORKSPACE] Config: .../runtime.json | Input: .../input | Output: .../output | Storage: memory (SQLite :memory:)
--------------------------------------------------------------------------------
  [1] Initialize Custom External Workspace Directory (init)
  [2] Run System Health & Config Check (doctor + validate-config)
  [3] Run Scenario S01 (Marketplace Refund Timeout & Dispute Overlap)
  [4] Run Scenario S02 (Resource Reassignment Handoff)
  [5] Run Scenario S14 (Conditional Compensation & Retained Obligation)
  [6] Run Scenario S24 (Stale Queued Message Invalidation)
  [7] Run Custom Organization Playbook (S05)
  [8] Run Full Verification & Ablation Suite (verify --suite all)
  [9] Configure Database Backend (Memory / SQLite / PostgreSQL / MySQL)
      Current: memory (SQLite :memory:)
  [R] Reset Runtime Configuration to Default Settings
  [0] Show This Main Menu
  [Q] Quit
================================================================================
Select an action [1-9 = Run | R = Reset Settings | 0 = Main Menu | Q = Quit]:
```

### Interactive Menu Flow & Safety Behavior

```mermaid
flowchart TD
    START["Launch 'rollback-control' (zero args, interactive TTY)"] --> DISC["Discover Active Workspace (CWD -> exe_dir -> persisted pointer -> Bundled Defaults)"]
    DISC -- "Valid bundle or defaults" --> MENU["Display Interactive Console Menu [1-9 | R | 0 | Q]"]
    DISC -- "WorkspaceConfigError" --> ERR["Print Actionable 4-Layer Error Report & Open Menu"]
    ERR --> MENU

    MENU -- "[1] init" --> PATH["Prompt Target Folder (strips Explorer/Finder quotes & macOS escaped spaces)"]
    PATH --> EXISTS{"Existing input/, output/ or runtime.json?"}
    EXISTS -- "Yes" --> WARN["Warn & Prompt Case-Insensitive (y/n)"]
    WARN -- "n / no" --> KEEP["Preserve Existing Workspace & Keep Active Pointer"] --> MENU
    WARN -- "y / yes" --> RESET["Clean Reset & Export Default input/ + output/ + runtime.json"] --> RELOAD1["Reload & Track Active Workspace"] --> MENU
    EXISTS -- "No" --> RESET

    MENU -- "[2-9]" --> BOOT{"In Bundled Defaults Mode?"}
    BOOT -- "Yes" --> AUTOBOOT["Auto-Bootstrap Default Workspace (input/, output/, runtime.json)"] --> EXEC
    BOOT -- "No" --> RELOAD2["Live-Reload & 4-Layer Validate Workspace JSON Edits"]
    RELOAD2 -- "Validation Error" --> FIX["Print Error Report (0 State Written) & Return to Menu"] --> MENU
    RELOAD2 -- "Valid" --> EXEC["Execute: [2] validate+doctor (read-only) | [3-7] S01/S02/S14/S24/S05 | [8] verify --suite all | [9] Configure DB Backend"]
    EXEC --> MENU

    MENU -- "[R] reset" --> RST["Confirm (y/n), Back Up & Restore Default runtime.json"] --> MENU
    MENU -- "[0] / M / ?" --> MENU
    MENU -- "Unrecognized input" --> INVALID["Print [INVALID SELECTION] hint, discard pasted type-ahead & re-prompt"] --> MENU
    MENU -- "[Q]" --> EXIT["Exit Cleanly (code 0)"]
```

Key interactive behaviors (`src/rollback_control/cli.py` and `src/rollback_control/runtime_config.py`):
- **Cross-platform path input (`[1]`):** Pasting or dragging a folder from Windows Explorer ("Copy as path") or macOS Finder automatically strips surrounding quotes (`'...'` / `"..."`) and unescapes POSIX `\ ` spaces.
- **Safe overwrite protection:** If `input/`, `output/`, or `runtime.json` already exists at the target path, the menu displays a `[WARNING]` banner and prompts `Do you want to continue? (y/n):` (case-insensitive). Answering `n` preserves all edits and output history.
- **Read-only diagnostics (`[2]`):** Runs `validate-config` + `doctor` without executing scenarios or writing trace files.
- **Guided database switching (`[9]`):** Lets non-technical users switch between In-Memory SQLite, Local SQLite File, PostgreSQL 15+, and MySQL 8.0+ InnoDB, atomically updating `runtime.json` without ever writing plaintext passwords. For PostgreSQL / MySQL it then asks for the password (hidden, kept in memory for the session only), tests the connection, and offers to create the database if it does not exist yet — an existing database is reused without being dropped or recreated.
- **Saved connections (`[9]` → `S1`, `S2`, ...):** every PostgreSQL / MySQL connection you save is remembered (without its password) in the optional `saved_connections` list of `runtime.json`, so you can switch MySQL ↔ PostgreSQL, or between two databases of the same kind, by number. `storage` remains the only active connection; `D` deletes a remembered one. Switching never copies or deletes data.
- **Tested before saving (`[9]`):** `runtime.json` is updated only after the new database was reached. If the test fails you choose `[1]` edit, `[2]` save anyway or `[3]` keep the previous database.
- **Override warning:** if `ROLLBACK_CONTROL_DB_DSN` or `ROLLBACK_CONTROL_DB_BACKEND` (environment or `.env`) makes commands use a different database than the saved one, the console prints `[OVERRIDE ACTIVE]` with the variable's name.
- **One database per workspace:** the first run with SQLite (file), PostgreSQL or MySQL records its database in `rollback_control.database.json` next to `runtime.json` (no username or password). A later run that would use another one, through `--db`, `--storage-backend`, a variable or an edited `runtime.json`, stops with `[DATABASE LOCKED]` before anything is written, because refunds saved in one database are invisible in the other. Only menu `[9]` changes it, after you confirm a warning. In-memory runs are never restricted.
- **Reset to defaults (`[R]`):** after a `y` confirmation, restores the runtime file in use to the default settings (in-memory database, no saved connections) and keeps the previous file as `<name>.bak`. It also repairs a damaged `runtime.json`. Workspace folders, databases and environment variables are not touched.
- **Live config reload before every action (`[2]`–`[9]`):** Edit any JSON file under `input/` or `runtime.json` while the menu stays open; the next selection automatically reloads and 4-layer validates your changes.
- **Automatic workspace persistence:** Remembers the initialized external workspace across sessions (`<venv>/.rollback_control_workspace.json`, `%LOCALAPPDATA%\rollback_control\active_workspace.json` on Windows, `~/Library/Application Support/rollback_control/active_workspace.json` on macOS, `${XDG_CONFIG_HOME:-~/.config}/rollback_control/active_workspace.json` on Linux, or `<exe_dir>/runtime.json` for standalone binaries).

---

## 5. Dynamic Organization Workspaces, `runtime.json` & Multi-Database Storage

### Initializing, Repairing & Validating External Workspaces

```bash
# Initialize an external workspace with editable input/, output/, and runtime.json
python -m rollback_control init --dir ./my_workspace/input --out-dir ./my_workspace/output

# Restore only missing default files without overwriting your custom edits
python -m rollback_control init --dir ./my_workspace/input --out-dir ./my_workspace/output --repair

# Non-interactively reset all workspace files back to factory defaults (skips y/n prompt)
python -m rollback_control init --dir ./my_workspace/input --out-dir ./my_workspace/output --force

# Validate runtime.json and every JSON file in input/ across all 4 fail-closed layers
python -m rollback_control --runtime ./my_workspace/runtime.json validate-config
python -m rollback_control --runtime ./my_workspace/runtime.json doctor
```

### 4-Tier Configuration Discovery Order

`load_runtime_bundle()` resolves configuration deterministically in strict precedence order:
1. **Explicit CLI flags** (`--config`, `--db`, `--storage-backend`, `--trace-sink`, `--out`) take precedence over both environment variables (`ROLLBACK_CONTROL_DB_DSN` / `ROLLBACK_CONTROL_DB_BACKEND`) and workspace settings for that invocation (and switching backends resets stale `dsn`/`port` defaults).
2. **Explicit `--runtime <path/to/runtime.json>`** loads the specified workspace.
3. **Active Workspace Discovery** checks `./runtime.json` (or `./input/runtime.json`), then the standalone binary host directory (`exe_dir`, unwrapping macOS `.app/Contents/MacOS` so files sit visibly beside the `.app`), then the persisted active-workspace pointer. (Frozen standalone executables auto-bootstrap a default workspace on first run, falling back to `~/rollback_control_workspace` if the binary folder is read-only.)
4. **Bundled Defaults (`rollback_control.defaults`)** when no workspace is initialized (Developer / Library / empty-directory wheel mode, writing outputs to `output/`).

> **Local `./runtime.json` Precedence Note:** If you run `rollback-control init` targeting a different directory while your current working directory already contains a `./runtime.json` (for example, the repository root), `init` prints a `[NOTE]` reminding you that the local `./runtime.json` still takes precedence over the saved active-workspace pointer unless you pass `--runtime <path/to/runtime.json>` or run from the new workspace directory.

### Workspace Directory Layout

Running `rollback-control init` creates the identical structure used in the repository root:

```text
<workspace_root>/
├── runtime.json                  # Schema v1.1: paths, storage (14 self-documented fields), scenario_configs, engine & default_action
├── input/
│   ├── configs/                  # s01_dispute_overlap.json, s01_with_issuer_posting.json, s02_reassignment.json, s02_gateway_handover.json, s14_compensation.json, s24_stale_invalidation.json
│   ├── policies/                 # default_policy.json (policy_revision, repair routes & template bindings)
│   ├── templates/                # approved_templates.json (anti-smuggling constrained notification schemas)
│   ├── manifests/                # provider_manifests.json (7 provider capability & freshness contracts)
│   └── workflows/                # s01_workflow.json, s02_workflow.json, s14_workflow.json, s24_workflow.json, s05_custom_playbook.json
└── output/                       # Canonical output directory (per-run trace folders & verification reports)
```

### `runtime.json` Storage Configuration & Database Backends

Every generated `runtime.json` (`schema_version: "1.1"`) includes a `"storage"` block with a 1-to-1 `_comment_<field>` explanation for each of the 14 attributes:

| `storage` Field | Default | Allowed Values & Behavior |
| :--- | :--- | :--- |
| `backend` | `"memory"` | `"memory"` (RAM-only SQLite, zero deps, flushed on exit), `"sqlite"` (local `.db` file, zero deps, no server needed), `"postgresql"` (PostgreSQL 15+ local or remote/cloud server), or `"mysql"` (MySQL 8.0+ InnoDB local or remote/cloud server) |
| `sqlite_file` | `"./output/rollback_control.db"` | Used **only** when `backend == "sqlite"` (auto-created on first run). Safely ignored when `backend` is `"memory"`, `"postgresql"`, or `"mysql"` |
| `host` | `"localhost"` | PostgreSQL/MySQL server hostname or IP (local or remote/cloud endpoint) |
| `port` | `5432` | Integer `1–65535` (defaults: `5432` for PostgreSQL, `3306` for MySQL) |
| `database` | `"rollback_control"` | Target database name on the PostgreSQL/MySQL server. Menu `[9]` offers to create it if missing; plain CLI commands need it to exist already |
| `username` | `"rollback_user"` | DB login user with DML privileges (plus DDL privileges when `auto_migrate: true`) |
| `password_env` | `"ROLLBACK_CONTROL_DB_PASSWORD"` | Environment variable name (or key in workspace `.env`) holding the DB password — **never** put plaintext passwords in `runtime.json` (`ROLLBACK_CONTROL_DB_PASSWORD_MYSQL` / `ROLLBACK_CONTROL_DB_PASSWORD_POSTGRESQL` is checked before it and `MYSQL_PWD` / `PGPASSWORD` after it, then an interactive masked prompt) |
| `dsn_env` | `"ROLLBACK_CONTROL_DB_DSN"` | Optional env var (or `.env` key) holding a full connection URI (`postgresql://...` or `mysql://...`) |
| `ssl_mode` | `"prefer"` | `"disable"`, `"allow"`, `"prefer"` *(default)*, `"require"` *(recommended for remote/cloud DBs)*, `"verify-ca"`, or `"verify-full"` (optional `ssl_ca` PEM path also supported) |
| `connect_timeout_sec` | `10` | Positive integer connection timeout in seconds |
| `pool_min_size` / `pool_max_size` | `1` / `10` | Thread-safe connection pool bounds (`pool_max_size >= pool_min_size >= 1`) |
| `auto_migrate` | `true` | `true` auto-creates all 20 tables, 2 immutability triggers, and 9 indexes under an advisory lock (`pg_advisory_xact_lock` / `GET_LOCK`); `false` for DBA-managed schemas |
| `trace_sink` | `"auto"` | `"auto"` (default: `memory` $\rightarrow$ disk `output/`; `sqlite` $\rightarrow$ DB `run_traces` + disk; `postgresql`/`mysql` $\rightarrow$ DB `run_traces` only), `"db"` *(rejected fail-closed with ephemeral `"memory"` storage)*, `"disk"`, or `"both"` |

**3-Tier Credential Resolution (Windows, macOS & Linux):**
1. **OS Environment Variable**, first match wins (or a full URI in `ROLLBACK_CONTROL_DB_DSN`):
   - MySQL: `ROLLBACK_CONTROL_DB_PASSWORD_MYSQL` → `ROLLBACK_CONTROL_DB_PASSWORD` → `MYSQL_PWD`
   - PostgreSQL: `ROLLBACK_CONTROL_DB_PASSWORD_POSTGRESQL` → `ROLLBACK_CONTROL_DB_PASSWORD` → `PGPASSWORD`

   Use the database-specific names when you keep different MySQL and PostgreSQL passwords on one machine; a database never reads the other one's variables. A custom `storage.password_env` name is checked first.
2. **Workspace `.env` File:** the same names, in the same order, in an optional gitignored `.env` placed next to `runtime.json` (parsed in pure Python with zero extra dependencies; warns on macOS/Linux if permissions are wider than `0600`).
3. **Interactive Masked Prompt:** In an interactive TTY, prompts safely with `getpass` if no password was found in env or `.env`.

**Interactive console session (`[2]`–`[9]`):** the first action of a session that needs the PostgreSQL / MySQL password never uses a stored one silently. If tier 1 or 2 supplies it, the console names the source (for example `environment variable ROLLBACK_CONTROL_DB_PASSWORD_MYSQL`, never the value) and asks `[1] Continue with this password` / `[2] Enter a different password`. The chosen password is verified by logging in (up to 3 attempts; a rejected stored password is not offered again), then kept **in memory only** and reused by every later action until you quit. A different password typed here applies to this session only and does not change the stored variable. Plain CLI commands (`doctor`, `demo`, ...) outside the menu keep the non-interactive tier order above, so scripts and CI never block.

> Credentials are **strictly rejected** if embedded in `runtime.json` (`SECURITY_VIOLATION_SECRET_IN_CONFIG`) and are automatically **redacted** (`user:***@host`) before logging, banners, `config.json`, or `run_traces`.

### Inspecting Database-Stored Traces (`traces` CLI)

```bash
# Local persistent SQLite file (zero extra dependencies)
python -m rollback_control demo --scenario S01 --db ./output/rollback_control.db
python -m rollback_control traces list --db ./output/rollback_control.db
python -m rollback_control traces show <run_id> --db ./output/rollback_control.db
python -m rollback_control traces export <run_id> --db ./output/rollback_control.db --out ./output

# PostgreSQL (Windows PowerShell)
$env:ROLLBACK_CONTROL_DB_PASSWORD_POSTGRESQL="your_password"
python -m rollback_control doctor --db postgresql://rollback_user@localhost:5432/rollback_control
python -m rollback_control demo --scenario S01 --db postgresql://rollback_user@localhost:5432/rollback_control
python -m rollback_control traces list --db postgresql://rollback_user@localhost:5432/rollback_control

# MySQL (Apple macOS / Linux Terminal)
export ROLLBACK_CONTROL_DB_PASSWORD_MYSQL="your_password"
python3 -m rollback_control doctor --db mysql://rollback_user@localhost:3306/rollback_control
python3 -m rollback_control demo --scenario S01 --db mysql://rollback_user@localhost:3306/rollback_control
python3 -m rollback_control traces list --db mysql://rollback_user@localhost:3306/rollback_control
```

> **Ephemeral `:memory:` Trace Safety:** `traces list --db :memory:` prints the disk `output/` notice and exits `0`, whereas `traces show` and `traces export` require a persistent database and exit `1` on `:memory:`. Likewise, `--db :memory: --trace-sink db` (or `"backend": "memory"` with `"trace_sink": "db"` in `runtime.json`) is rejected fail-closed so the only run trace is never discarded on process exit.

### 4-Layer Fail-Closed Validation (`validate-config`)

Before any scenario or workflow executes, `runtime_config.py` validates every file and aborts with zero state changes (exit code `2`) if any issue is found:
- **Layer 1 (Structure & Presence):** Verifies all 5 `input/` directories exist, contain `.json` files, and include all mapped `scenario_configs`.
- **Layer 2 (Syntax & Secret Hygiene):** Parses UTF-8 / UTF-8-BOM JSON with exact line/column error reporting and rejects plaintext secret keys (`secret`, `private_key`, `password`, `api_key`, `access_token`) or embedded URI passwords.
- **Layer 3 (Schema & Anti-Smuggling):** Enforces typed `storage` settings (including `VALID_STORAGE_BACKENDS`, `VALID_TRACE_SINKS`, `VALID_SSL_MODES`), scenario config schemas, provider manifest contracts, and notification template rules (forbidding completion wording inside pending templates).
- **Layer 4 (Cross-File Integrity & DAG Safety):** Verifies that policies and workflows reference valid template IDs, registered participants/verifiers, valid playbook actions, and cycle-free workflow DAGs (3-color DFS), then computes a content-addressed SHA-256 provenance digest (`config_digest`).

---

## 6. Running Scenarios, Custom Playbooks & CLI Flags

### CLI Commands (All Scenarios & Suites)

```bash
# S01: Marketplace Refund Timeout & Bank Dispute Overlap ($400 USD: obligation OPEN, completion BLOCKED, recipient deliveries=1)
python -m rollback_control demo --scenario S01 --mode mock --config input/configs/s01_dispute_overlap.json

# S01 Variant: Custom EUR 750 with verified FINAL issuer posting (obligation RESOLVED, completion DELIVERED, recipient deliveries=2)
python -m rollback_control demo --scenario S01 --mode mock --config input/configs/s01_with_issuer_posting.json

# S02: Employee Offboarding Resource Reassignment Handoff
python -m rollback_control demo --scenario S02 --mode mock --config input/configs/s02_reassignment.json

# S02 Variant: payment gateway handover (API key, webhook endpoint and merchant account need a new owner)
python -m rollback_control demo --scenario S02 --mode mock --config input/configs/s02_gateway_handover.json

# S14: Conditional Compensation (If-Match 412 conflict, retained obligation, scoped status notice)
python -m rollback_control demo --scenario S14 --mode mock --config input/configs/s14_compensation.json

# S24: Stale Queued Message Invalidation (verified manual recovery -> Gate 2 STALE_BLOCKED)
python -m rollback_control demo --scenario S24 --mode mock --config input/configs/s24_stale_invalidation.json

# S05: Declarative Organization Playbook (runs input/workflows/s05_custom_playbook.json with zero Python code)
python -m rollback_control run --workflow S05 --mode mock

# Full automated verification (acceptance + 5 ablations + 5 deterministic comparisons; exits non-zero if any check or invariant fails)
python -m rollback_control verify --suite all
python -m rollback_control verify --suite acceptance
python -m rollback_control benchmark
```

### Global & Subcommand CLI Flags

| Flag | Default | Purpose |
| :--- | :--- | :--- |
| `--runtime` *(global, before subcommand)* | `None` | Explicit path to `runtime.json` targeting a specific workspace |
| `--scenario` *(on `demo`)* / `--workflow` *(on `run`)* | *(required)* | Case-insensitive: `S01` (`DISPUTE_OVERLAP`, `SCENARIO_1`), `S02` (`REASSIGNMENT`, `SCENARIO_2`), `S14`, `S24`, `S05`, or any custom workflow in `input/workflows/` |
| `--mode` | `mock` | Execution mode (`mock` runs fully offline with zero external credentials) |
| `--config` | `None` | Path or bare filename (resolved against CWD first, then active `configs_dir`) of a scenario JSON config |
| `--db` | From `runtime.json` (`:memory:`) | Override DB path or URI (`:memory:`, `./output/s14.db`, `postgresql://...`, `mysql://...`). Rerunning against a persistent DB safely advances `execution_id` (`<id>_run2`, `<id>_run3`, ...) preserving all 18 audit tables |
| `--storage-backend` | From `runtime.json` (`memory`) | Override storage backend (`memory`, `sqlite`, `postgresql`, `mysql`) on `doctor`, `demo`, `run`, and `traces`; takes precedence over `ROLLBACK_CONTROL_DB_DSN` and clears stale `dsn`/`port` when switching backends |
| `--trace-sink` | From `runtime.json` (`auto`) | Override trace destination (`auto`, `db`, `disk`, `both`) on `demo` and `run` (`db` is rejected fail-closed with ephemeral `:memory:` storage) |
| `--out` | `output/` | Base output directory (also supported on `verify`, `benchmark`, and `traces export`) |

### Executable Scenarios & Custom Playbooks Overview

| Scenario | Core Failure Injected | Conventional Baseline Failure | `rollback_control` Execution | Invariant Preserved |
| :--- | :--- | :--- | :--- | :--- |
| **S01** (`s01_dispute_overlap.json` / `s01_with_issuer_posting.json`) | Unconfirmed $400 refund times out while cardholder files $400 bank chargeback and worker restarts with fresh token | Platform retries refund independently, crediting $1,200 on a $400 charge (300% exposure) | Reuses stable occurrence (`EXISTING_REUSED`); records authenticated dispute overlap ($800); withholds automatic retry; separates processor status/ARN (`821`) from optional `FINAL` issuer posting (`840`, `VERIFIER_ISSUER_POSTING_FINAL`) | Duplicate retry suppressed; $800 overlap retained; processor-only & `PROVISIONAL` block completion (`1` delivery); verified `FINAL` posting (€750 variant) resolves `PAYMENT_REFUND_OBLIGATION` (`2` deliveries) while `DISPUTE_MUTUAL_EXCLUSION` remains `ACTIVE` |
| **S02** (`s02_reassignment.json` / `s02_gateway_handover.json`) | Multi-resource offboarding reassignment fails partway; partial witness submitted and ops work item created | Partial observation or work-item receipt prematurely triggers completion notice | `ALL_SUBJECTS_MATCH` rejects partial witness; `VERIFIER_WORK_ITEM_HANDOFF` qualifies only `TPL_REASSIGNMENT_PENDING_V1`; completion blocked until native-fence tombstone (`VERIFIER_RESOURCE_REASSIGNMENT`) resolves original obligation | Zero premature completions; pending handoff carries verified ticket/owner; completion dispatched only after full temporal closure |
| **S14** (`s14_compensation.json`) | Rollback attempted on host account after intervening cleaning fee (-$50 deduction, v8 $\rightarrow$ v9) | Blind restore resets balance to $1,000, clobbering the cleaning fee ($50 lost update) | Sealed `PreDispatchInversePlan` executes conditional inverse (`If-Match: 8`), failing with `412`; `HOST_RECOVERY_OBLIGATION` transitions to `CONFLICT_BLOCKED`; verified repair ticket qualifies `TPL_HOST_ADJUSTMENT_PENDING_V1` | Cleaning fee preserved at $1,100 (v9); premature completion blocked at Gate 1 (`BLOCKED_BY_ORIGINAL_OBLIGATION`) |
| **S24** (`s24_stale_invalidation.json`) | Pending notice queued at `auth_rev=3`; operator completes verified manual recovery (v9 $\rightarrow$ v10, $950) before delayed queue worker claims | Delayed queue worker sends stale "Adjustment Pending" message after recovery completed | Verified resolution transitions `HOST_RECOVERY_OBLIGATION` to `RESOLVED` and bumps `auth_revision` (v3 $\rightarrow$ v4); Gate 2 detects `REVISION_GUARD_FAILED` and transitions outbox row to `STALE_BLOCKED` | Stale notification permanently suppressed; exactly 0 ghost notices sent |
| **S05** (`s05_custom_playbook.json`) | Declarative JSON organization playbook: $500 refund timeout + bank dispute + early completion attempt + escalation ticket + `FINAL` issuer posting | Custom workflows require hand-coded glue bypassing template/obligation guards | Executed end-to-end by `playbook_runner.py` (`rollback-control run --workflow S05`) through `CoordinatorLedger`, `EvidenceVerifierRegistry`, and `CredentialHoldingGateway` with zero Python code | Early completion blocked; qualified pending notice delivered; `FINAL` issuer posting resolves `PAYMENT_REFUND_OBLIGATION` and unlocks final completion |

### Authoring Custom Declarative Playbooks (`input/workflows/*.json`)

Copy `input/workflows/s05_custom_playbook.json` (set `"mode": "playbook"` and a unique `"workflow_id"`) to define custom workflows using 9 declarative actions executed through Gate 1, Gate 2, and `CredentialHoldingGateway`:
- `seed_payment`, `seed_host_account`, `dispatch_refund`, `inject_dispute`
- `qualify_work_item_repair`, `dispatch_pending_notice`
- `submit_issuer_posting`, `attempt_completion_notice`, `dispatch_completion_notice`

`submit_issuer_posting` takes an optional `credit_route` (default `"REFUND"`). Any other route, such as `"DISPUTE"`, is rejected and the refund obligation stays `OPEN`.

Keep `"obligation_type": "CUSTOMER_CREDIT"` in the `predecessor` block of a refund playbook. With another type, or none, the refund's real bank credit is rejected and the refund stays `OPEN`.

You can also append extra successor steps directly into `input/workflows/s01_workflow.json`–`s24_workflow.json`.

---

## 7. Input Configuration Field Reference (`input/configs/*.json`)

All typed schemas and boundary validators live in `src/rollback_control/scenarios/config.py`. Top-level keys starting with `_` (e.g., `"_description"`) are ignored automatically; UTF-8 with or without BOM (`utf-8-sig`) is supported; unknown fields, wrong types, unsafe template identifiers, and invalid timelines are rejected fail-closed.

### S01 (`S01DisputeConfig`)
| Field | Default | Description & Constraints |
| :--- | :--- | :--- |
| `tenant_id`, `execution_id`, `db_path` | `"tenant_mkt"`, `"exec_pay_01"`, `":memory:"` | Execution scope and optional per-scenario storage override |
| `payment_id`, `currency`, `destination_scope` | `"pay_tx_901"`, `"USD"`, `"cardholder_acct_901"` | Payment & cardholder scope (`payment_id`, `currency` must match `^[A-Za-z0-9_.:@-]{1,64}$`) |
| `original_amount`, `refund_amount`, `max_allowable_credit` | `400`, `400`, `400` | Positive integers; `refund_amount <= max_allowable_credit` (partial refunds supported) |
| `dispute_id`, `dispute_amount` | `"disp_chrg_888"`, `400` | Bank chargeback safe identifier and positive integer amount |
| `idempotency_key`, `idempotency_retention_sec`, `refund_occurrence_id` | `"idemp_ref_101"`, `60`, `"occ_refund_901"` | Deduplication key, retention horizon (`>= 1` sec), and logical occurrence ID |
| `dispatch_time` .. `reconciliation_time` | `1`, `10`, `50`, `55`, `58`, `65` | Non-negative integers: `dispatch <= timeout <= dispute <= restart <= retry_check <= reconciliation` |
| `remaining_delay_bound_sec`, `safety_margin_sec`, `clock_drift_rho` | `5.0`, `1.0`, `0.0001` | Claim 11 retry acceptance interval parameters (`B >= 0`, `M >= 0`, `0 <= rho < 1`) |
| `include_final_issuer_posting`, `issuer_posting_time`, `issuer_posting_finality` | `false`, `75`, `"FINAL"` | Optional FIG. 8 `840`/`841` posting route (`"FINAL"` resolves `PAYMENT_REFUND_OBLIGATION`; `"PROVISIONAL"` keeps it `OPEN`) |
| `witness_valid_until`, `token_expiry` | `120`, `120` | Positive integers, both strictly `> retry_check_time` |
| `trace_reference_value`, `assigned_owner`, `recipient` | `"arn_74928100421"`, `"payments_ops_q2"`, `"customer@example.com"` | Trace reference (ARN), safe-identifier ops owner, and notification recipient |

### S02 (`S02ReassignmentConfig`)
| Field | Default | Description & Constraints |
| :--- | :--- | :--- |
| `tenant_id`, `execution_id`, `db_path` | `"tenant_ent"`, `"exec_reassignment_01"`, `":memory:"` | Execution scope and optional storage override |
| `resources` | `["res_srv_01", "res_srv_02"]` | Non-empty list of resource IDs bound by `ALL_SUBJECTS_MATCH` (`s02_reassignment.json` uses 3 resources) |
| `destination_owner`, `accountable_owner`, `issue_ref` | `"dest_owner_q7"`, `"q7_owner"`, `"reassignment_failure_srv"` | Target owner, safe-identifier work-item owner, and issue reference |
| `repair_time`, `dispatch_time`, `resolution_time` | `10`, `15`, `30` | Non-negative integers (`dispatch >= repair`; `resolution >= dispatch` when resolution enabled) |
| `witness_valid_until`, `token_expiry` | `90`, `95` | Positive integers, both strictly `> dispatch_time` |
| `recipient`, `include_reassignment_resolution` | `"ops_lead@example.com"`, `true` | Notification recipient; `false` leaves `REASSIGNMENT_ORIGINAL_OBLIGATION` `OPEN` |

### S14 (`S14CompensationConfig`)
| Field | Default | Description & Constraints |
| :--- | :--- | :--- |
| `tenant_id`, `execution_id`, `db_path` | `"tenant_mkt"`, `"exec_s14_host_02"`, `":memory:"` | Execution scope and optional storage override |
| `host_id`, `initial_version`, `initial_balance` | `"host_acc_42"`, `7`, `1000` | Safe-identifier host account ID, initial version (`>= 1`), and starting balance |
| `forward_delta`, `intervening_delta` | `150`, `-50` | Non-zero integer deltas for forward adjustment and concurrent update triggering `412` |
| `forward_time` .. `dispatch_time` | `1`, `20`, `30`, `35`, `40` | Non-negative integers: `forward <= intervening <= compensation <= repair <= dispatch` |
| `assigned_owner`, `recipient`, `witness_valid_until`, `token_expiry` | `"billing_ops_q7"`, `"host_owner@example.com"`, `100`, `100` | Owner, recipient, and deadlines strictly `> dispatch_time` |

### S24 (`S24InvalidationConfig`)
| Field | Default | Description & Constraints |
| :--- | :--- | :--- |
| `tenant_id`, `execution_id`, `db_path` | `"tenant_mkt"`, `"exec_s24_host_02"`, `":memory:"` | Execution scope and optional storage override |
| `host_id`, `conflict_version`, `conflict_balance` | `"host_acc_42"`, `9`, `1100` | Safe-identifier host account ID, conflicted version (`>= 1`), and starting balance |
| `manual_recovery_delta` | `-150` | Non-zero integer recovery adjustment applied before delayed Gate 2 claim |
| `qualification_time`, `queue_time`, `recovery_time`, `claim_time` | `35`, `40`, `45`, `50` | Non-negative integers: `qualification <= queue < recovery <= claim` |
| `assigned_owner`, `witness_valid_until`, `token_expiry` | `"billing_ops_q7"`, `100`, `100` | Safe-identifier work-item owner and deadlines strictly `> queue_time` |

---

## 8. Where Outputs Are Generated (`output/` & DB `run_traces`)

Every scenario `demo` or `run` command writes artifacts according to `storage.trace_sink`:
- **Disk (`output/` — default for `"memory"` and `"sqlite"`):** Creates a distinct per-run subdirectory `<scenario>_<execution_id>_<UTC_timestamp>_<short_id>/` containing:
  - `config.json` — pure resolved scenario parameters (credentials redacted; directly replayable via `--config`).
  - `<scenario>_trace.json` (or `<workflow_id>_playbook_trace.json`) — execution evidence + `provenance` (`run_id`, `timestamp_utc`, `package_version`, `commit`, `commit_source`, `config_source`, `config_sha256`, `storage_backend`, `runtime_config_digest`).
- **Database (`run_traces` table — default for `"postgresql"`, `"mysql"`, and `"sqlite"`):** Persists the full trace JSON, sanitized `config_snapshot`, and `provenance` atomically inside the target database (queryable via `rollback-control traces list|show|export`).
- **Git hygiene:** `.gitignore` ignores all generated files under `output/*` while preserving the empty directory via `output/.gitkeep`.
- **Zero-subprocess commit provenance:** Local checkouts read `.git/HEAD` directly in pure Python (`source_head`), source ZIPs without `.git` report `unavailable`, and installed wheels read build-time `build_provenance.json` (`wheel_metadata`, overridable via `ROLLBACK_CONTROL_BUILD_COMMIT`).

| Command | Generated Output Path (under `output/`, or in DB `run_traces`) |
| :--- | :--- |
| `demo --scenario S01` | `s01_<exec_id>_<ts>_<id>/dispute_overlap_trace.json` + `config.json` |
| `demo --scenario S02` | `s02_<exec_id>_<ts>_<id>/s02_reassignment_trace.json` + `config.json` |
| `demo --scenario S14` | `s14_<exec_id>_<ts>_<id>/s14_trace.json` + `config.json` |
| `demo --scenario S24` | `s24_<exec_id>_<ts>_<id>/s24_trace.json` + `config.json` |
| `run --workflow S05` | `s05_<exec_id>_<ts>_<id>/s05_playbook_trace.json` + `config.json` |
| `verify --suite acceptance` | `acceptance_verification.json` (plus `ablation_results.json` and S01/S14/S24 folders) |
| `verify --suite ablations` | `ablation_results.json` |
| `verify --suite benchmarks` / `benchmark` | `baseline_comparison.json` |

---

## 9. Python API Example

```python
from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.storage import create_storage_engine

# Choose any backend: ":memory:" (default), "./output/audit.db", "postgresql://...", or "mysql://..."
with create_storage_engine(":memory:") as storage:
    coord = CoordinatorLedger(storage_engine=storage)

    tenant_id = "tenant_mkt"
    exec_id = "exec_demo_01"
    occ_id = "occ_refund_101"
    params = {
        "payment_id": "pay_901",
        "amount": 400,
        "currency": "USD",
        "idempotency_key": "idemp_101",
    }

    # Initialize conserved-capacity credit exposure cap (fail-closed by default)
    coord.exposure_manager.initialize_account(
        "pay_901", max_allowable_credit=400, currency="USD", tenant_id=tenant_id
    )

    # PRE-GATE: Issue digest-bound single-use authorization token
    token = coord.issue_authorization_token(
        tenant_id=tenant_id,
        exec_id=exec_id,
        occurrence_id=occ_id,
        participant_id="processor_pay_v1",
        op_name="refund",
        params=params,
        token_id="T_DEMO_01",
        expiry=100,
    )

    # GATE 1: Atomic authorization via CredentialHoldingGateway
    auth_result = coord.gateway.authorize(
        tenant_id=tenant_id,
        exec_id=exec_id,
        token=token,
        occurrence_id=occ_id,
        participant_id="processor_pay_v1",
        op_name="refund",
        params=params,
        deadline=100,
    )
    print("Gate 1 Status:", auth_result["status"])  # NEW_CREATED

    # GATE 2: Guarded dispatch-claim immediately before wire transmission
    claim_result = coord.gate2_claim(tenant_id, exec_id, occ_id)
    print("Gate 2 Claimed:", claim_result["success"])  # True
    print("Dispatch State:", claim_result["outbox_record"]["dispatch_state"])  # CLAIMED
```

See [examples/quickstart.py](examples/quickstart.py), [examples/s14_demo.py](examples/s14_demo.py), and [examples/s24_demo.py](examples/s24_demo.py) for runnable scripts.

---

## 10. Quick Experiment Recipes

1. **Test Claim 14 `PROVISIONAL` vs. `FINAL` Issuer Posting (and Partial Refunds):** Copy `input/configs/s01_with_issuer_posting.json`, change `"issuer_posting_finality"` from `"FINAL"` to `"PROVISIONAL"`, and re-run S01 — the coordinator rejects provisional posting, keeps `Customer-Credit Obligation: OPEN`, and blocks completion (`Mock Recipient Deliveries: 1` vs. `2` for `FINAL`, preserving both run folders under `output/`).
2. **Test Claim 11 Custom Retention Horizon (`idempotency_retention_sec`):** Lower `"idempotency_retention_sec"` to `20` and set `"dispute_time": 25`, `"restart_time": 30`, `"retry_check_time": 35`, `"reconciliation_time": 40` in a copy of `s01_dispute_overlap.json` to trigger `RETENTION_BOUNDARY_EXCEEDED`.
3. **Test Claim 12 Custom Host Balances:** Set `"initial_balance": 2000`, `"forward_delta": 300`, `"intervening_delta": -75` in a copy of `s14_compensation.json` — `If-Match:8` fails with `412`, preserving the `-$75` update at `$2225` (`v9`).
4. **Test Claim 2–4 Multi-Resource Handoff Without Resolution:** Set `"include_reassignment_resolution": false` in a copy of `s02_reassignment.json` to observe partial-witness rejection, pending handoff dispatch, and `REASSIGNMENT_ORIGINAL_OBLIGATION` staying `OPEN`.
5. **Test Live Workspace Reload & Custom Playbook (`S05`):** Run `python -m rollback_control` (zero args), pick `[1]` to initialize an external workspace, edit `input/workflows/s05_custom_playbook.json`, pick `[2]` to validate, `[7]` to execute live, and `[9]` to test switching backends.

---

## 11. Empirical Verification, Wheel Checks, Tests & Static Analysis

Running `python -m rollback_control verify --suite all` executes five ablations and five deterministic simulation comparisons. In the token-refresh case, both paths reuse the same provider idempotency key. Inspect `baseline_comparison.json` for the amount the processor recorded for each path, the number of controller invariants preserved, and the number of baseline cases with a defect. The other cases exercise specific choices such as blind compensation and delayed dispatch. A publication comparison with a durable Saga/outbox implementation and crash/restart measurements is a separate experiment.

### Running Tests & Static Checks

```bash
# 1. Zero-dependency stdlib unittest runner (all tests/test_*.py modules)
python tests/run_tests.py
python -m unittest discover -s tests -v

# 2. Optional developer tools (pytest, mypy, ruff)
python -m pytest tests -v
python -m mypy src backend.py packaging
python -m ruff check src tests backend.py packaging

# 3. Run standalone example scripts
python examples/quickstart.py
python examples/s14_demo.py
python examples/s24_demo.py
```

**Continuous integration (`.github/workflows/ci.yml`, `.github/workflows/ci-macos.yml` & `.github/workflows/macos-runner-recovery.yml`):** every pull request into `main` runs ruff, mypy, pytest, `validate-config` / `doctor` and the acceptance suite on **Linux and Windows** with Python 3.12 and 3.13 (`fail-fast: false`, so one platform failing never cancels the others). Pull requests touching packaging, workflows, CLI, runtime configuration, or storage — plus every `main` merge (chained right after `build-binaries.yml` completes so `main` never requests two concurrent macOS VMs at once) — additionally run the full Python 3.12 & 3.13 suite on **macOS** (`macos-15-intel` in `ci-macos.yml`, avoiding GitHub's congested macOS arm64 pool). The release workflow (`build-binaries.yml`) automatically builds and clean-room smoke-tests the frozen Windows, macOS (`arm64` + `x86_64`, on `macos-26`) and Linux (`x86_64`, also against live PostgreSQL and MySQL servers) standalone packages after merge, and `macos-runner-recovery.yml` (`ubuntu-latest`) automatically performs a single cross-pool retry if a GitHub-hosted macOS runner fails acquisition. For a release, that retry is a **second attempt of the same run**: it keeps the finished packages, builds macOS on `macos-15`, publishes, and the run turns green. It is skipped if `main` already has a newer commit, whose own run releases the same code. If the second attempt gets no runner either, choose **Re-run failed jobs**, which switches pools again. Avoid **Re-run all jobs** on an older commit that has no release of its own, because it could publish older code under a new version.

**Testing database code locally:**
- Tests must not depend on your own machine's settings. Tests that read database passwords clear every variable the lookup reads first (`_DB_ENV_VARS` in `tests/test_dynamic_runtime_workspace.py`: `ROLLBACK_CONTROL_DB_PASSWORD_MYSQL`, `ROLLBACK_CONTROL_DB_PASSWORD_POSTGRESQL`, `ROLLBACK_CONTROL_DB_PASSWORD`, `MYSQL_PWD`, `PGPASSWORD`, `ROLLBACK_CONTROL_DB_DSN`, `ROLLBACK_CONTROL_DB_BACKEND`); add any new password variable there.
- The lookup order lives in one place, `db_password_variable_names()` in `src/rollback_control/runtime_config.py`; `lookup_db_password()` and the menu `[9]` `[PASSWORD FOUND]` prompt both use it.
- On Windows, when no password is found, `password_variable_restart_hint()` checks the registry for one of those names saved in the user or system settings but missing from the running process (set after the terminal / IDE started) and prints a `[NOTE]` to restart. It only checks that a non-empty value exists (the value is discarded at once, never stored, printed or used as a password) and returns nothing on macOS / Linux. `tests/test_dynamic_runtime_workspace.py` stubs the registry reader in `setUp` so variables saved on the developer's own machine never change test output.
- Your own database settings live in the gitignored **`runtime.local.json`**. In a source checkout (a clone or a source download) menu `[9]` creates it and every command uses it automatically; the shared `runtime.json` is never changed. An explicit `--runtime <file>` still takes priority for reading.
- CI runs `python packaging/check_runtime_defaults.py`, which fails with the names of the changed fields if `runtime.json` is not the default one, or if a personal file was added to Git by force. Run it with `--fix` to restore the defaults. It runs after a push, so it blocks the merge but cannot remove values already pushed.
- The test suite never uses your settings: `tests/isolation.py` runs every test in an empty temporary folder without your `runtime.local.json`, `.env` or database variables (both with pytest and `tests/run_tests.py`).
- To repeat the refund tests on your own local servers, and to run races between parallel workers, run `python tests/live_database_checks.py postgresql` (or `mysql`). It is started by hand only: never add it to the test suite or a CI workflow. It uses the connection in `runtime.local.json`, needs permission to create databases, and works only in temporary `rollback_control_live_*` databases, which it drops afterwards. Use a development server only.

### Verifying an Installed Wheel from an Empty Directory (Windows PowerShell)

```powershell
$wdir = Join-Path $env:TEMP "rc_wheel_check"
python -c "import backend; print(backend.build_wheel(r'$wdir\dist'))"
python -m venv "$wdir\venv"
& "$wdir\venv\Scripts\python.exe" -m pip install --no-index --no-deps (Get-ChildItem "$wdir\dist\rollback_control-*-py3-none-any.whl").FullName
New-Item -ItemType Directory -Force -Path "$wdir\empty" | Out-Null
Push-Location "$wdir\empty"
& "$wdir\venv\Scripts\python.exe" -m rollback_control verify --suite acceptance
Pop-Location
Remove-Item -Recurse -Force $wdir
```

---

## 12. Project Layout

```text
rollback-control/
├── runtime.json                    # Repo-root workspace runtime config (v1.1; memory default, self-documented storage block)
├── input/                          # Editable organization configs/, policies/, templates/, manifests/, workflows/ (tracked in Git)
├── output/                         # Canonical output directory (contains .gitkeep; generated run artifacts ignored by .gitignore)
├── src/rollback_control/           # Core library package (zero runtime dependencies)
│   ├── core/                       # WorkflowCompiler (3-color DFS DAG check), EvidenceVerifierRegistry, CoordinatorLedger, CredentialHoldingGateway, CompensationController, RetryController, ClockAuthority, EvidenceSigner, TelemetrySink & BoundedLRUCache
│   ├── adapters/                   # 7 declared provider capability manifests, AdapterRegistry, TransportPolicy & gateway-enforced provider adapters (payment_processor, host_ledger, work_item)
│   ├── storage/                    # Pluggable StorageBackend protocol & StorageConfig (protocol.py), StorageError hierarchy (errors.py), 20-table SQLite/PostgreSQL/MySQL DDLs (schema.py), modular SQLiteStorageEngine (sqlite_*.py), shared RelationalStorageBase (relational_base.py), PostgresStorageEngine (postgres_engine.py), MySQLStorageEngine (mysql_engine.py) & menu [9] provisioning (provisioning.py: lazy driver checks, doctor driver report, connection probe, create-database-if-missing)
│   ├── reconciliation/             # Conserved-capacity credit exposure ledger & consumable evidence lots
│   ├── scenarios/                  # S01, S02, S14, S24 executable scenarios, declarative playbook_runner (S05 & custom workflows) & typed JSON config / TraceSink writer
│   ├── simulation/                 # Isolated ground-truth evaluation oracle & fault simulator
│   ├── verification/               # Acceptance suite (5 automated code checks + 3 governance gates, incl. Gate 6 MIT/CITATION verification)
│   ├── benchmarks/                 # Conventional baseline comparison & 5-factor ablation engine
│   ├── defaults/                   # Canonical bundled configs/, policies/, templates/, manifests/, workflows/ & runtime.json
│   ├── runtime_config.py           # Dynamic workspace engine, cross-platform pointer persistence, 3-tier secret resolver (per-database password variables, session-only menu passwords), init/repair & 4-layer config validator
│   ├── workspace_database.py       # Keeps a workspace on the database of its first run
│   ├── cli.py                      # Interactive console menu ([0-9, R, Q]), menu [9] database wizard & CLI (init, validate-config, doctor, demo, run, traces, reviews, verify, benchmark)
│   ├── _scm_version.py             # Stdlib-only version resolver: the Git release tag is the single version source
│   └── __main__.py                 # python -m rollback_control support
├── packaging/                      # Standalone frozen binary entrypoint (entry.py), Windows builder (build_windows_exe.ps1), macOS builder (build_macos_dmg.sh), Linux builder (build_linux.sh), live PostgreSQL/MySQL check of a packaged executable (smoke_test_databases.sh), PDF manual renderer (render_manual_pdf.py), CI check for a default runtime.json (check_runtime_defaults.py), enterprise THIRD_PARTY_LICENSES.txt generator (third_party_licenses.py) & license texts the wheels do not ship (licenses/: GPL-3.0, LGPL-2.1, Python, libpq and the native libraries inside psycopg-binary)
├── .github/workflows/              # Linux & Windows CI (ci.yml), path-filtered PR + post-release main macOS CI (ci-macos.yml), out-of-band macOS runner recovery (macos-runner-recovery.yml) & automated unified Windows/macOS/Linux standalone binary builds + GitHub Releases workflow (build-binaries.yml)
├── tests/                          # Automated stdlib unittest suite (run with pytest or tests/run_tests.py)
│   ├── run_tests.py                # Standalone stdlib unittest runner (zero third-party deps)
│   ├── conftest.py & isolation.py  # Run every test without the developer's own settings or database
│   ├── live_database_checks.py     # Manual only (never in CI): refund checks on local PostgreSQL / MySQL servers
│   ├── test_acceptance_packaging.py
│   ├── test_benchmark_comparison.py
│   ├── test_config_scenarios.py
│   ├── test_docs_sync.py           # Docs vs code: schema/manifest counts, menus, CLI, playbook actions, test list & links
│   ├── test_durable_concurrency.py
│   ├── test_dynamic_runtime_workspace.py
│   ├── test_evidence_authority.py
│   ├── test_gateway_refund_outcomes.py
│   ├── test_identity_uncertainty.py
│   ├── test_local_runtime_settings.py # runtime.local.json in a source checkout, CI defaults check & test isolation
│   ├── test_money_reconciliation.py        # Credit exposure, evidence lots & refund vs. dispute credit identity
│   ├── test_multi_db_storage_and_traces.py # 20-table DDL parity, PostgreSQL & MySQL adapters, TraceSink, secrets, one-bank-credit-per-refund checks & Windows/macOS workspace parity
│   ├── test_patent_claims_r7.py
│   ├── test_patent_claims_r7_hardening.py
│   ├── test_patent_claims_r7_p1_p11.py
│   ├── test_patent_r7_arch_audit_fixes.py
│   ├── test_phase1_production_hardening.py
│   ├── test_phase2_service_safety.py
│   ├── test_phase3_security_clock_registry.py
│   ├── test_phase4_observability.py
│   ├── test_phase5_architecture_dag_and_modularity.py
│   ├── test_release_bundle_and_manual_pdf.py # USER_MANUAL.pdf rendering, Windows/macOS/Linux release archive contracts & CI auto-release workflow checks
│   ├── test_release_versioning.py  # SemVer auto-tagging, Git-tag-derived package version & version-derived classifiers
│   ├── test_s14_s24_scenarios.py
│   ├── test_saved_connections_and_reset.py
│   └── test_workspace_database_lock.py # One database per workspace: record, refusals & confirmed switch
├── docs/
│   └── USER_MANUAL.md              # Architecture deep-dive, formal contracts, scenario walkthroughs & enterprise adoption guide
├── examples/                       # quickstart.py, s14_demo.py, s24_demo.py
├── pyproject.toml                  # PEP 517/660 package spec (zero core deps + optional postgres, mysql, db, dev, sim extras; version & classifiers dynamic)
├── backend.py                      # Pure Python PEP 517/660 build backend (Git-tag version, extras metadata, fail-closed LICENSE/NOTICE bundling, clean sdist & build_provenance.json)
├── .git_archival.txt               # Filled in by `git archive` so GitHub source downloads carry the release version
├── CITATION.cff                    # Academic citation metadata (MIT)
├── ADOPTERS.md                     # Organizations using rollback-control (add yours by pull request)
├── CONTRIBUTING.md                 # MIT contributor guidelines, zero-dep core rule & verification standards
├── LICENSE                         # MIT License
├── NOTICE                          # Copyright, MIT attribution & optional third-party DB driver license notice
└── SECURITY.md                     # Security policy and private vulnerability reporting
```

---

## 13. Documentation, Security, Citation & License

- **Adopters:** [ADOPTERS.md](ADOPTERS.md) — Organizations using rollback-control. Using it? Add yourself with a pull request.
- **User Manual:** [docs/USER_MANUAL.md](docs/USER_MANUAL.md) — Formal contracts, scenario sequence diagrams, enterprise adoption runbook, and ablation matrix.
- **Relational Schema & DDLs:** [src/rollback_control/storage/schema.py](src/rollback_control/storage/schema.py) — Authoritative 20-table SQLite, PostgreSQL 15+, and MySQL 8.0+ DDLs with immutability triggers and secondary indexes.
- **Security & Vulnerability Reporting:** Report security issues privately per [SECURITY.md](SECURITY.md). Never commit credentials, customer payment details, or `.env` files.
- **License & Attribution:** Distributed under the **MIT License**. See [LICENSE](LICENSE) and [NOTICE](NOTICE). Core `rollback_control` has zero third-party runtime dependencies; optional database extras (`postgres`, `mysql`, `db`) pull independent third-party packages under their own upstream licenses (documented in [NOTICE](NOTICE)). The `-enterprise` release packages bundle those drivers and ship `THIRD_PARTY_LICENSES.txt`, generated at build time by [packaging/third_party_licenses.py](packaging/third_party_licenses.py) from the installed drivers' own license files plus [packaging/licenses/](packaging/licenses/); the build fails if any listed component's license text is missing.
- **Citation:** Cite the release you used (see [CITATION.cff](CITATION.cff) or GitHub's *Cite this repository*); add `version = {X.Y.Z}` from [GitHub Releases](https://github.com/rollback-control/rollback-control/releases) or `rollback-control --version`.

```bibtex
@software{rollback_control_2026,
  author = {De, Nilotpal and Datta, Amit and Ghose, Rishu},
  title = {rollback\_control: A Distributed Recovery Controller with Retained Obligations and Two-Gate Authorization},
  year = {2026},
  license = {MIT},
  url = {https://github.com/rollback-control/rollback-control}
}
```
