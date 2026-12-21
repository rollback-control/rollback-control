# `rollback_control` User Manual

**Version:** `1.x` (see [latest release](https://github.com/rollback-control/rollback-control/releases/latest)) | **Platforms:** Windows (10 / 11), Apple MacBook (macOS Intel & Apple Silicon) & Linux (64-bit x86_64) | **Distribution:** Self-Contained Standalone Executable

Welcome to the official **`rollback_control`** User Manual. `rollback_control` is delivered as a **ready-to-run standalone application** (`rollback-control.exe` for Windows, `rollback-control` / `rollback-control.app` for Apple MacBook, and `rollback-control` for Linux).

> **No Technical Setup Required:** You do **not** need to install Python, run package managers, configure virtual environments, or install any software libraries or database drivers. Everything required to run the application is built directly into the executable.  
> **Optional Database Service Only:** By default, `rollback_control` runs completely offline with zero external services (using built-in In-Memory or Local SQLite File storage). An external **PostgreSQL 15+** or **MySQL 8.0+ (InnoDB)** database service is required **only** if you choose to store your coordination state and run traces in PostgreSQL or MySQL.

---

## How to Use This Manual

| Your Role | Recommended Reading Path |
| :--- | :--- |
| **External User / Operations / Business Analyst** *(Windows, Apple MacBook or Linux)* | Read **Sections 1–7** to launch the application, use the guided Interactive Console Menu (`[0–9, R, Q]`), edit workspace configurations safely, switch storage modes, inspect output reports, and troubleshoot common issues. |
| **Workflow Author / QA Evaluator** | Read **Sections 3–7** and **Section 11** to customize policies/templates, author no-code JSON playbooks (`S05`), and run the built-in automated verification and ablation suites. |
| **Database Administrator (DBA) / System Architect** | Read **Sections 5 and 8–11** for PostgreSQL/MySQL setup, the Two-Gate control-plane architecture, the 20-table relational schema (with 2 immutability triggers and 9 indexes), provider contracts, and enterprise operational runbooks. |

---

## Table of Contents

1. [What `rollback_control` Does (Plain-Language Overview)](#1-what-rollback_control-does-plain-language-overview)
2. [Getting Started: Setup & First Launch (Windows, Apple MacBook & Linux)](#2-getting-started-setup--first-launch-windows-apple-macbook--linux)
3. [Using the Interactive Console Menu (`[0–9, R, Q]`)](#3-using-the-interactive-console-menu-09-r-q)
4. [Understanding & Configuring Your Workspace (`runtime.json` & `input/`)](#4-understanding--configuring-your-workspace-runtimejson--input)
5. [Database Persistence, Credentials & Trace Inspection (Windows, Apple MacBook & Linux)](#5-database-persistence-credentials--trace-inspection-windows-apple-macbook--linux)
6. [Running Scenarios, Customizing Inputs & Building No-Code Playbooks](#6-running-scenarios-customizing-inputs--building-no-code-playbooks)
7. [Troubleshooting & FAQ (Windows, Apple MacBook & Linux)](#7-troubleshooting--faq-windows-apple-macbook--linux)
8. [System Architecture & Formal Control-Plane Contracts (Technical Reference)](#8-system-architecture--formal-control-plane-contracts-technical-reference)
9. [Relational Storage Schema, Provider Contracts, Security & Observability](#9-relational-storage-schema-provider-contracts-security--observability)
10. [Enterprise Adoption Roadmap, Financial Rules & Operational Runbook](#10-enterprise-adoption-roadmap-financial-rules--operational-runbook)
11. [Automated Verification, Ablation Matrix & Reproducibility](#11-automated-verification-ablation-matrix--reproducibility)

---

## 1. What `rollback_control` Does (Plain-Language Overview)

When online marketplaces, payment platforms, or enterprise IT systems execute multi-step actions — such as refunding a customer, reversing a host account adjustment, or reassigning resources during employee offboarding — networks time out, servers restart, people intervene manually, and banks send concurrent chargebacks.

Traditional workflow tools often make costly mistakes during these edge cases. `rollback_control` acts as a **safety controller** that checks verified evidence before allowing external payments, account adjustments, or customer notifications to leave your system.

### Four Real-World Problems Prevented

| Real-World Problem | What Goes Wrong in Conventional Systems | How `rollback_control` Prevents It |
| :--- | :--- | :--- |
| **1. Duplicate Refunds After a Crash** | A server sends a $400 refund, crashes before hearing back, restarts with a new request token, and sends a **second $400 refund**. | Locks each logical action to a stable identity (`tenant`, `execution`, `occurrence`). A restarted worker automatically reuses the existing record instead of creating a duplicate. |
| **2. Overwritten Account Balances** | A system tries to undo an earlier +$150 credit by restoring an old snapshot, accidentally wiping out a legitimate -$50 cleaning fee posted in between. | Seals a pre-dispatch inverse plan before acting and uses conditional version checks (`If-Match`). If the balance changed (`412 Precondition Failed`), it preserves the -$50 fee and escalates safely to an accountable ops ticket. |
| **3. Stale ("Ghost") Customer Messages** | A "Your issue is still pending" email sits in a delayed queue. An agent resolves the issue manually, yet the delayed queue sends the outdated email anyway. | Performs a **Gate 2** safety check right before sending. Because the issue is now resolved, Gate 2 blocks the outdated message (`STALE_BLOCKED`), delivering **0** ghost notices. |
| **4. Dispute Overlap & Premature "Completed" Emails** | A customer receives both a merchant refund and a bank chargeback (exceeding the original purchase), or a "Completed" email goes out just because a support ticket was opened. | Enforces a conserved-capacity credit ledger, separates receipt-only tickets and processor statuses from final bank settlement, and blocks "Completed" emails until verified final proof arrives. One bank credit can close only one refund, and a dispute credit cannot close a refund. |

> **Using it for refunds?** Read [Known Limits](#known-limits) first. They explain what the controller cannot check for you.

### Key Benefits for External Users
- **Zero Installation Overhead:** Simply extract the package for Windows, Apple macOS or Linux into a folder and launch it — no runtime installers, libraries, or external tools required.
- **Works Offline Out of the Box:** Runs immediately using built-in In-Memory or Local SQLite File storage with zero external servers or cloud credentials.
- **No Coding Required:** Use the guided **Interactive Console Menu (`[0–9, R, Q]`)**, edit plain JSON settings files in any text editor (Notepad, TextEdit, gedit, VS Code), and run custom multi-step playbooks (`S05`).
- **Safe by Default (Fail-Closed):** Every configuration edit is checked across **4 validation layers** before anything runs. If there is a typo or unsafe wording, the app stops cleanly with plain-English fix instructions and writes zero bad state.
- **Built-In Multi-Database Support:** Switch anytime between In-Memory, Local SQLite File, **PostgreSQL 15+**, or **MySQL 8.0+ (InnoDB)** (local or cloud database service) without installing any extra drivers (SQLite is built into every release; PostgreSQL and MySQL drivers are bundled in the **Enterprise** profile executable).

---

## 2. Getting Started: Setup & First Launch (Windows, Apple MacBook & Linux)

### Prerequisites Checklist

| Requirement | Needed? | Notes |
| :--- | :---: | :--- |
| **Python, virtual environments, or software libraries** | **No** | Fully bundled inside the Windows, Apple macOS and Linux executables. |
| **Database client drivers** | **No** | SQLite, PostgreSQL 15+, and MySQL 8.0+ drivers are all built directly into the standalone release executable — nothing extra to install. Just enter your connection details in menu `[9]`. `doctor` confirms driver availability (`Database Drivers:` line). |
| **Internet connection** | **No** | All built-in scenarios, custom playbooks, and verification suites run 100% offline. |
| **External database service (PostgreSQL 15+ or MySQL 8.0+)** | **Optional** | Needed **only** if you choose to connect to PostgreSQL or MySQL instead of the built-in In-Memory or Local SQLite File modes. |

---

### Setup & First Launch on Windows (Windows 10 / 11)

1. **Download and extract the Windows package** (`rollback-control_vX.Y.Z-windows-x64-enterprise.zip` from GitHub Releases, which bundles `rollback-control_vX.Y.Z.exe`, its `_internal\` runtime folder, built-in SQLite + PostgreSQL + MySQL drivers, `USER_MANUAL.pdf`, `LICENSE.txt`, `NOTICE.txt`, and `THIRD_PARTY_LICENSES.txt`) into a personal working folder that you have permission to write to — for example:
   - `C:\Users\<YourName>\rollback-control\` or `D:\rollback-control\`
   - *(Tip: Keep the `_internal\` folder beside `rollback-control_vX.Y.Z.exe` — do not move the `.exe` out of the extracted folder by itself. Avoid placing the folder inside read-only locations such as `C:\Program Files\` so your editable `input/` and `output/` folders appear right beside the application.)*
2. **Locate `rollback-control.exe` (e.g., `rollback-control_vX.Y.Z.exe`)** inside that folder.
3. **Launch the application** by double-clicking **`rollback-control.exe`**.
   - *If Windows Defender SmartScreen displays "Windows protected your PC"*: click **More info** $\rightarrow$ **Run anyway** (this appears only on first launch for newly downloaded executables).
   - *If Windows 11 **Smart App Control** blocks the executable*: Smart App Control hard-blocks unsigned executables with no override button. On Smart App Control-enforced machines, install the Python wheel from the same GitHub Release instead (`pip install "rollback_control-X.Y.Z-py3-none-any.whl[db]"`, with the version you downloaded). See [OS Security Prompts & Integrity Verification](#os-security-prompts--integrity-verification-windows-apple-macbook--linux) in Section 7 for SHA-256 verification and step-by-step guidance.
4. **Automatic First-Run Workspace Setup:** On first launch, the application automatically creates:
   - `runtime.json` (workspace & storage settings)
   - `input/` (editable configs, policies, templates, manifests, and workflows)
   - `output/` (saved run reports and traces)
   - *(If `rollback-control.exe` is launched from a read-only folder, the application automatically creates your writable workspace at `C:\Users\<YourName>\rollback_control_workspace\` instead.)*
5. **Optional Command-Line Health Check (Windows PowerShell or Command Prompt):**
   Open PowerShell inside your `rollback-control` folder and run:
   ```powershell
   .\rollback-control_vX.Y.Z.exe --version
   .\rollback-control_vX.Y.Z.exe validate-config
   .\rollback-control_vX.Y.Z.exe doctor
   ```
   *(In Windows PowerShell, always prefix executables in the current folder with `.\`. Unicode symbols render automatically without changing console settings.)*

---

### Setup & First Launch on Apple MacBook (macOS — Intel & Apple Silicon)

1. **Download the Apple macOS package** from GitHub Releases matching your Mac — `rollback-control_vX.Y.Z-macos-arm64-enterprise.dmg` (or `.zip`) for Apple Silicon (M1/M2/M3/M4), or `rollback-control_vX.Y.Z-macos-x86_64-enterprise.dmg` (or `.zip`) for Intel MacBooks (each bundles `rollback-control_vX.Y.Z.app`, built-in SQLite + PostgreSQL + MySQL drivers, `USER_MANUAL.pdf`, `INSTALL_MACOS.txt`, `LICENSE.txt`, `NOTICE.txt`, and `THIRD_PARTY_LICENSES.txt`) — and create a personal working folder inside your Home directory in Finder, for example:
   - `~/rollback-control/` (i.e., `/Users/<YourName>/rollback-control/`)
   - *(Important: Move the app out of a mounted `.dmg` under `/Volumes/...`, out of Downloads, and avoid read-only `/Applications` if you want `input/` and `output/` right beside the app. If launched from a read-only location or under macOS Gatekeeper AppTranslocation, `rollback_control` automatically and safely creates your editable workspace at `~/rollback_control_workspace`.)*
2. **Copy `rollback-control_vX.Y.Z.app`** into that folder. (This manual calls it `rollback-control.app` for short.)
3. **First-Time Launch (macOS Gatekeeper):**
   - Hold **Control**, click **`rollback-control.app`** in Finder, choose **Open**, and click **Open** in the confirmation dialog. *(After the first launch, normal double-clicking works every time. See [OS Security Prompts & Integrity Verification](#os-security-prompts--integrity-verification-windows-apple-macbook--linux) in Section 7 for SHA-256 verification and Terminal `xattr` instructions.)*
4. **Automatic First-Run Workspace Setup:** On first launch, the application automatically creates `runtime.json`, `input/`, and `output/` right next to the app. When launched as a `.app` bundle, it automatically unwraps `.app/Contents/MacOS` so your editable folders sit **visibly beside `rollback-control.app` in Finder** without ever altering the app bundle itself.
5. **Optional Command-Line Health Check (macOS Terminal):**
   ```bash
   cd ~/rollback-control
   ./rollback-control_vX.Y.Z.app/Contents/MacOS/rollback-control_vX.Y.Z --version
   ./rollback-control_vX.Y.Z.app/Contents/MacOS/rollback-control_vX.Y.Z validate-config
   ./rollback-control_vX.Y.Z.app/Contents/MacOS/rollback-control_vX.Y.Z doctor
   ```

---

### Setup & First Launch on Linux (64-bit x86_64)

Works on Ubuntu 22.04+, Debian 12+, RHEL / AlmaLinux / Rocky Linux 9+ and other distributions with glibc 2.34 or newer (`ldd --version` shows yours). ARM computers and Alpine Linux are not supported by this package; install the Python wheel there.

1. **Download** `rollback-control_vX.Y.Z-linux-x86_64-enterprise.tar.gz` from GitHub Releases. It contains the application, built-in SQLite + PostgreSQL + MySQL drivers, `USER_MANUAL.pdf`, `INSTALL_LINUX.txt`, `LICENSE.txt`, `NOTICE.txt`, and `THIRD_PARTY_LICENSES.txt`.
2. **Extract and launch it** in a terminal, in a folder you can write to:
   ```bash
   tar -xzf rollback-control_vX.Y.Z-linux-x86_64-enterprise.tar.gz -C ~
   cd ~/rollback-control_vX.Y.Z
   ./rollback-control_vX.Y.Z
   ```
   *(Keep the `_internal/` folder beside the executable.)*
3. **Automatic First-Run Workspace Setup:** `runtime.json`, `input/` and `output/` are created beside the executable, or in `~/rollback_control_workspace` if that folder is read-only.
4. **Optional Command-Line Health Check:**
   ```bash
   ./rollback-control_vX.Y.Z --version
   ./rollback-control_vX.Y.Z validate-config
   ./rollback-control_vX.Y.Z doctor
   ```

If something does not work, see [Linux Tips](#linux-tips) in Section 7.

---

### Typing Commands: Use Your Actual File Name

Downloaded files carry the version in their name. To keep the examples short, this manual writes `.\rollback-control.exe` and `./rollback-control`. When you type a command, use your own file name instead:

| System | The manual shows | Type this (replace `X.Y.Z` with your version) |
| :--- | :--- | :--- |
| **Windows** | `.\rollback-control.exe doctor` | `.\rollback-control_vX.Y.Z.exe doctor` |
| **Apple MacBook** | `./rollback-control doctor` | `./rollback-control_vX.Y.Z.app/Contents/MacOS/rollback-control_vX.Y.Z doctor` |
| **Linux** | `./rollback-control doctor` | `./rollback-control_vX.Y.Z doctor` |

Type the first letters and press **Tab** to complete the name. The interactive menu needs none of this.

---

### Checking That Everything Works

When healthy, Windows, Apple MacBook and Linux all display:
- `CONFIGURATION STATUS: VALID. READY FOR EXECUTION.`
- `SYSTEM HEALTH: ALL CHECKS OPERATIONAL. READY FOR EVALUATION.`

A `[WARN]` line is advisory and does not fail either command. For example, `[WARN] Trace Storage` appears when PostgreSQL / MySQL is configured but `storage.trace_sink` is `"disk"`, so run reports are kept only as JSON files in `output/` instead of the database's `run_traces` table. Set it to `"auto"` (database) or `"both"` (database + disk) if that was not intended.

---

## 3. Using the Interactive Console Menu (`[0–9, R, Q]`)

For everyday use, you do not need to memorize any command-line flags. Launch `rollback_control` with **no arguments**:
- **Windows:** Double-click `rollback-control.exe` (or run `.\rollback-control.exe` in PowerShell / Command Prompt).
- **Apple MacBook:** Double-click `rollback-control.app` (or run `./rollback-control` in Terminal).
- **Linux:** Run `./rollback-control` in a terminal.

The guided Interactive Console opens immediately:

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

### Interactive Console Workflow

```mermaid
flowchart TD
    START["Launch Executable (Double-Click or Zero Args)"] --> DISC["Discover Active Workspace<br/>(Current Folder -> App Folder -> Saved Pointer -> Built-In Defaults)"]
    DISC -- "Valid Config" --> MENU["Display Interactive Console Menu [1-9 | R | 0 | Q]"]
    DISC -- "Config Error" --> ERR["Show Actionable 4-Layer Error Report & Open Menu"]
    ERR --> MENU

    MENU -- "[1] Initialize Workspace" --> PATH["Ask for Target Folder<br/>(Auto-cleans Windows quotes & macOS escaped spaces)"]
    PATH --> EXISTS{"Existing input/, output/ or runtime.json?"}
    EXISTS -- "Yes" --> WARN["Show WARNING & Ask (y/n)"]
    WARN -- "n / no" --> KEEP["Keep Existing Files & Active Workspace"] --> MENU
    WARN -- "y / yes" --> RESET["Clean Reset & Write Default Workspace"] --> RELOAD1["Switch Active Workspace"] --> MENU
    EXISTS -- "No" --> RESET

    MENU -- "[2-9] Run Action" --> BOOT{"Using Built-In Defaults?"}
    BOOT -- "Yes" --> AUTOBOOT["Auto-Create Default Workspace"] --> EXEC
    BOOT -- "No" --> RELOAD2["Live-Reload & 4-Layer Validate All JSON Edits"]
    RELOAD2 -- "Invalid JSON / Rule" --> FIX["Show Exact File, Line & Fix (0 State Written)"] --> MENU
    RELOAD2 -- "Valid" --> EXEC["Execute Action:<br/>[2] Health Check | [3-7] Scenarios | [8] Verify Suite | [9] DB Setup"]
    EXEC --> MENU

    MENU -- "[R] Reset Settings" --> RST["Ask (y/n), Keep a Backup & Restore Default runtime.json"] --> MENU
    MENU -- "[0] Main Menu" --> MENU
    MENU -- "Invalid Input" --> INVALID["Show [INVALID SELECTION] Hint & Re-Prompt"] --> MENU
    MENU -- "[Q] Quit" --> EXIT["Exit Cleanly (Code 0)"]
```

### What Each Menu Option Does

| Option | Action | Plain-Language Description |
| :---: | :--- | :--- |
| **`[1]`** | **Initialize Custom External Workspace** | Creates a fresh folder containing `runtime.json`, `input/` (all editable JSON files), and `output/`. **Drag-and-drop friendly:** Paste a path from Windows Explorer (**Shift + Right-Click $\rightarrow$ Copy as path**) or drag a folder from Apple macOS Finder straight into the prompt — surrounding quotes (`"..."` / `'...'`) and macOS escaped spaces (`\ `) are cleaned automatically. If a workspace already exists there, a clear `[WARNING]` and `(y/n)` prompt protect your files from accidental overwrite. |
| **`[2]`** | **System Health & Config Check** | Runs **read-only** `validate-config` and `doctor` checks. Verifies every JSON file, database connection, 20-table schema, 7 provider contracts, and secret hygiene without running scenarios or writing trace files. |
| **`[3]`** | **Run Scenario S01** | Runs the **Marketplace Refund Timeout & Bank Dispute Overlap** scenario using `input/configs/s01_dispute_overlap.json`. |
| **`[4]`** | **Run Scenario S02** | Runs the **Employee Offboarding Resource Reassignment Handoff** scenario using `input/configs/s02_reassignment.json`. |
| **`[5]`** | **Run Scenario S14** | Runs the **Conditional Compensation (`If-Match` 412) & Retained Obligation** scenario using `input/configs/s14_compensation.json`. |
| **`[6]`** | **Run Scenario S24** | Runs the **Stale Queued Message Invalidation** scenario using `input/configs/s24_stale_invalidation.json`. |
| **`[7]`** | **Run Custom Playbook (S05)** | Executes your organization's declarative no-code workflow from `input/workflows/s05_custom_playbook.json`. |
| **`[8]`** | **Run Full Verification Suite** | Runs the complete built-in automated acceptance suite (`5/5`), 5-factor ablation suite (`ABL-01`–`ABL-05`), and 5-dimension baseline comparison. |
| **`[9]`** | **Configure Database Backend** | Opens a guided wizard to switch between **In-Memory SQLite**, **Local SQLite File**, **PostgreSQL 15+**, and **MySQL 8.0+**. Each answer is checked as you type it (port `1`–`65535`; SSL/TLS mode `disable`, `allow`, `prefer`, `require`, `verify-ca` or `verify-full`; trace storage `auto` (database only) or `both` (database + JSON files in `output/`); disk-only storage is not offered for a database (it remains available via `storage.trace_sink` / `--trace-sink` for advanced use); SQLite path must be a file, not a folder) and re-asked with a clear `[INVALID INPUT]` hint. Nothing is written until you confirm the summary with `y` (`[y/n]`, case-insensitive; Enter alone is not an answer) **and** the new database was tested; if the test fails you can edit the settings, save them anyway or keep the previous database. PostgreSQL / MySQL connections are remembered without their passwords, so you can switch back by typing `S1`, `S2`, ... (see [Switching Between Saved Connections](#switching-between-saved-connections)); `C`, `n`, Ctrl+C or closing input leave `runtime.json` untouched. The update is transactional: if the new settings fail validation, `runtime.json` is restored byte-for-byte and the console stays open. Re-configuring the backend that is already saved offers your saved values in `[brackets]`, so pressing Enter keeps them. For **Local SQLite File**, the wizard then opens the file (creating it and its folder if needed) and reports `[CREATED]` for a new file or `[FOUND]` for an existing one, which is reused with its data intact. For **PostgreSQL / MySQL**, the wizard then asks for the database password (typing is hidden; up to 3 attempts). If a password is already stored in an environment variable (`ROLLBACK_CONTROL_DB_PASSWORD_MYSQL` / `ROLLBACK_CONTROL_DB_PASSWORD_POSTGRESQL`, the shared `ROLLBACK_CONTROL_DB_PASSWORD`, or `MYSQL_PWD` / `PGPASSWORD`) or in the workspace `.env`, it tells you which one was found (never its value) and asks whether to **[1] continue with it** or **[2] enter a different password** for this session. It then tests the connection and reports a plain status such as `[CONNECTED]`, `[LOGIN FAILED]`, `[DATABASE NOT FOUND]`, `[PERMISSION DENIED]`, `[SERVER UNREACHABLE]` or `[DRIVER MISSING]`. If the database does not exist yet, it offers to create it (`Create database '...' now? [y/n]`); an existing database is reused as is and never dropped, recreated or altered, and the 20 tables are added only where missing. The password is kept **in memory for the current session only** (reused by `[2]` and scenario runs, cleared when you quit) and is **never** written into JSON files, `.env` or logs. Step-by-step instructions: [Connecting to PostgreSQL or MySQL Step by Step](#connecting-to-postgresql-or-mysql-step-by-step-menu-9). |
| **`[R]`** | **Reset Runtime Configuration** | Restores the runtime file in use (normally `runtime.json`) to its default settings: In-Memory database, no saved connections, and the original scenario, engine and default-action values. It asks `[y/n]` first and keeps your previous file next to it as `runtime.json.bak`. It also repairs a damaged `runtime.json`. **Not changed:** your databases and their data, the `input/` and `output/` folders (including custom folder locations), and environment variables. To undo a reset, close the application and rename the `.bak` file back to `runtime.json`. |
| **`[0]`** | **Show Main Menu** | Redisplays the active workspace banner and this option list at any time, so you never have to scroll back after a long scenario or verification run (you can also type `M`, `MENU`, `H`, `HELP`, or `?`). After every action the console prints `Action finished. Enter 0 to display the main menu, ...` as a reminder. |
| **`[Q]`** | **Quit** | Closes the application cleanly (you can also type `QUIT` or `EXIT`). Pressing Enter on an empty line simply re-prompts, so a stray keystroke never closes the console window. Any other input shows an `[INVALID SELECTION]` message on the same screen and re-prompts; if a block of text is accidentally pasted, the remaining pasted lines are discarded instead of each producing an error. |

### Two Everyday Conveniences Built Into the Menu
1. **Live Configuration Reload (No Restart Needed):** Keep the Interactive Console open while editing any JSON file inside `input/` (in Notepad, Apple TextEdit in Plain Text mode, or VS Code). Save the file, return to the console, and pick `[2]`–`[8]` — the application automatically reloads and validates your latest edits before running.
2. **Automatic Workspace Memory:** Once you initialize a custom external workspace via `[1]`, `rollback_control` remembers it across restarts:
   - **Windows:** `%LOCALAPPDATA%\rollback_control\active_workspace.json`
   - **Apple MacBook (macOS):** `~/Library/Application Support/rollback_control/active_workspace.json`
   - **Linux:** `~/.config/rollback_control/active_workspace.json`
   - **Application Folder Default:** `<app_folder>/runtime.json` (or `~/rollback_control_workspace/runtime.json` if the app folder is read-only)

---

## 4. Understanding & Configuring Your Workspace (`runtime.json` & `input/`)

### Workspace Folder Layout

Every initialized workspace has the same clean, self-contained folder layout:

```text
<your_workspace_folder>/
├── runtime.json                  # Master settings (paths, database storage, scenario mapping, engine flags)
├── .env                          # Optional (user-created, never shared): local DB password / DSN
├── input/
│   ├── configs/                  # Scenario parameters (amounts, currencies, accounts, timelines)
│   │   ├── s01_dispute_overlap.json
│   │   ├── s01_with_issuer_posting.json
│   │   ├── s02_reassignment.json
│   │   ├── s02_gateway_handover.json
│   │   ├── s14_compensation.json
│   │   └── s24_stale_invalidation.json
│   ├── policies/                 # Recovery policy & approved repair routes
│   │   └── default_policy.json
│   ├── templates/                # Approved notification message schemas (anti-smuggling)
│   │   └── approved_templates.json
│   ├── manifests/                # Provider capability & freshness contracts (7 providers)
│   │   └── provider_manifests.json
│   └── workflows/                # Workflow DAGs & no-code custom playbooks
│       ├── s01_workflow.json
│       ├── s02_workflow.json
│       ├── s14_workflow.json
│       ├── s24_workflow.json
│       └── s05_custom_playbook.json
└── output/                       # Generated run traces, config snapshots & verification reports
```

> **Tip:** Hidden OS metadata files such as `.DS_Store`, `._*`, `Thumbs.db`, and `desktop.ini` are automatically ignored when initializing or validating workspaces.

### How `rollback_control` Finds Your Configuration (4-Tier Precedence)

Configuration is always resolved in this strict priority order:
1. **Explicit CLI Flags** (`--config`, `--db`, `--storage-backend`, `--trace-sink`, `--out`) — take precedence over both environment variables (`ROLLBACK_CONTROL_DB_DSN` / `ROLLBACK_CONTROL_DB_BACKEND`) and `runtime.json` for that single run (switching backends resets stale `dsn`/`port` defaults).
2. **Explicit `--runtime <path/to/runtime.json>`** — targets a specific workspace file (placed *before* the subcommand).
3. **Active Workspace Discovery** — checks `./runtime.json` (or `./input/runtime.json`) in your current folder, then the application folder (unwrapping `.app/Contents/MacOS` on macOS), then your saved active-workspace pointer.
4. **Built-In Factory Defaults** — auto-bootstrapped into a writable workspace on first launch if no workspace exists yet.

> **Note on Local `./runtime.json` Precedence:** If you run `init` to create a *different* workspace while your current terminal folder already contains a `./runtime.json`, `init` displays a `[NOTE]` reminding you that the local `./runtime.json` takes precedence over the saved pointer when running without `--runtime`. Either `cd` into the new workspace folder or pass `--runtime <new_workspace>/runtime.json` before the subcommand.

### Creating, Repairing & Resetting Workspaces from the Command Line

**Windows (PowerShell):**
```powershell
# Create a new workspace in a custom folder
.\rollback-control.exe init --dir .\my_workspace\input --out-dir .\my_workspace\output

# Safely restore ONLY missing default files (preserves all of your custom edits!)
.\rollback-control.exe init --dir .\my_workspace\input --out-dir .\my_workspace\output --repair

# Non-interactively wipe and reset all workspace files back to factory defaults
.\rollback-control.exe init --dir .\my_workspace\input --out-dir .\my_workspace\output --force
```

**Apple MacBook & Linux (Terminal):**
```bash
# Create a new workspace in a custom folder
./rollback-control init --dir ./my_workspace/input --out-dir ./my_workspace/output

# Safely restore ONLY missing default files (preserves all of your custom edits!)
./rollback-control init --dir ./my_workspace/input --out-dir ./my_workspace/output --repair

# Non-interactively wipe and reset all workspace files back to factory defaults
./rollback-control init --dir ./my_workspace/input --out-dir ./my_workspace/output --force
```

---

### Complete `runtime.json` Reference (Schema v1.1)

You can inspect or edit `runtime.json` in any plain-text editor (Notepad, VS Code, gedit, nano, or Apple TextEdit in Plain Text mode). Every attribute in the `storage` section includes a built-in `_comment_<field>` description directly inside the file.

*(Any JSON key beginning with `_`, such as `"_description"` or `"_comment_backend"`, is a human-readable comment and is safely ignored by the application.)*

#### 1. `paths` Section
Relative paths are resolved from the folder containing `runtime.json`:

| Field | Default | Purpose |
| :--- | :--- | :--- |
| `configs_dir` | `"./input/configs"` | Folder containing scenario input JSON files. |
| `policies_dir` | `"./input/policies"` | Folder containing `default_policy.json`. |
| `templates_dir` | `"./input/templates"` | Folder containing `approved_templates.json`. |
| `manifests_dir` | `"./input/manifests"` | Folder containing `provider_manifests.json`. |
| `workflows_dir` | `"./input/workflows"` | Folder containing workflow DAGs and custom playbooks (`S05`, etc.). |
| `output_dir` | `"./output"` | Folder where disk trace runs and verification reports are saved. |
| `db_path` | `":memory:"` | Shorthand DB path synced with `storage` when using `memory` or `sqlite`. |

#### 2. `storage` Section (All 14 Self-Documented Fields + Optional `ssl_ca`)

| Field | Default | Allowed Values & Plain-English Meaning |
| :--- | :--- | :--- |
| `backend` | `"memory"` | `"memory"` (built-in RAM-only SQLite, no DB service needed, cleared on exit), `"sqlite"` (built-in persistent local `.db` file, no DB service needed), `"postgresql"` (external PostgreSQL 15+ local or cloud server), or `"mysql"` (external MySQL 8.0+ InnoDB local or cloud server). |
| `sqlite_file` | `"./output/rollback_control.db"` | Used **only** when `backend` is `"sqlite"`. Relative or absolute file path (Windows: `"D:/data/rc.db"`, macOS: `"/Users/alice/data/rc.db"`, Linux: `"/home/alice/data/rc.db"`). Auto-created on first run. Ignored for other backends. |
| `host` | `"localhost"` | PostgreSQL/MySQL server address (`"localhost"` for a local database service, or cloud hostname like `"db.example.com"`). |
| `port` | `5432` | Server port `1–65535` (standard defaults: `5432` for PostgreSQL, `3306` for MySQL). |
| `database` | `"rollback_control"` | Name of the database to use on your PostgreSQL or MySQL server. Menu `[9]` offers to create it if it does not exist yet; command-line runs need it to exist already. |
| `username` | `"rollback_user"` | Database login username (needs read/write DML privileges, plus DDL table-creation privileges when `auto_migrate` is `true`). |
| `password_env` | `"ROLLBACK_CONTROL_DB_PASSWORD"` | Name of the environment variable (or `.env` key) that holds the database password. **Never type your actual password here.** `ROLLBACK_CONTROL_DB_PASSWORD_MYSQL` / `ROLLBACK_CONTROL_DB_PASSWORD_POSTGRESQL` is checked before it, and `MYSQL_PWD` / `PGPASSWORD` after it (see *Database Passwords*). |
| `dsn_env` | `"ROLLBACK_CONTROL_DB_DSN"` | Optional name of an environment variable (or `.env` key) holding a full connection URL (`postgresql://...` or `mysql://...`). |
| `ssl_mode` | `"prefer"` | Encryption setting for PostgreSQL/MySQL: `"disable"`, `"allow"`, `"prefer"` *(default)*, `"require"` *(recommended for cloud/remote DBs)*, `"verify-ca"`, or `"verify-full"`. |
| `ssl_ca` *(optional)* | *(omitted)* | Optional path to a custom CA certificate PEM file when using `"verify-ca"` or `"verify-full"`. |
| `connect_timeout_sec` | `10` | Seconds (`>= 1`) to wait before reporting an unreachable database server. |
| `pool_min_size` | `1` | Minimum idle pooled connections (`>= 1`) for PostgreSQL/MySQL. |
| `pool_max_size` | `10` | Maximum concurrent pooled connections (`>= pool_min_size`) for PostgreSQL/MySQL. |
| `auto_migrate` | `true` | `true` automatically creates all 20 tables, 2 immutability triggers, and 9 indexes on first connection under a safe advisory lock; set `false` when your DBA manages the schema manually. |
| `trace_sink` | `"auto"` | Where run traces are written: `"auto"` (`memory` $\rightarrow$ disk `output/`; `sqlite` $\rightarrow$ DB + disk; `postgresql`/`mysql` $\rightarrow$ DB `run_traces` table only), `"db"` *(rejected fail-closed when paired with ephemeral `"memory"` storage)*, `"disk"`, or `"both"`. With `postgresql`/`mysql`, use `"auto"` or `"both"` (the only choices Menu `[9]` offers); `"disk"` is an advanced override that keeps run reports out of the database and makes `doctor` / `validate-config` print an advisory `[WARN] Trace Storage` line (exit code unchanged). |

**Optional `saved_connections` list:** menu `[9]` adds this list when you save a PostgreSQL or MySQL connection, so you can switch back later. Each entry uses the same field names as `storage` (never a password). Only `storage` is active; the list is validated with the same rules and can be removed at any time. Versions of the application released before this feature do not know this field; remove the list (or use menu `[R]`) before opening the same file with an older version.

#### 3. `scenario_configs`, `engine`, and `default_action` Sections
- **`scenario_configs`**: Maps each built-in scenario (`S01`, `S02`, `S14`, `S24`) to its default filename in `input/configs/`.
- **`engine`**: Safety and memory bounds:
  - `strict_manifest_freshness` (`true`): Rejects stale evidence exceeding provider `max_age_sec`.
  - `require_initialized_exposure` (`true`): Refuses refunds unless a credit cap has been initialized.
  - `max_cache_entries` (`1024`) and `max_event_log_entries` (`2048`): Caps in-memory structures for long-running sessions.
- **`default_action`**: Stores defaults (`command`: `"interactive_or_help"`, `scenario`: `"S01"`, `mode`: `"mock"`, `suite`: `"acceptance"`).

---

### 4-Layer Fail-Closed Configuration Validation (`validate-config`)

Before any scenario runs, `rollback_control` validates every file in your workspace across **4 strict layers**. If any issue is found, execution stops immediately with **exit code `2`** and **zero state changes**, printing the exact file, line/column, field, problem, and plain-English fix instructions:

1. **Layer 1 — Structure & Presence:** Confirms all 5 `input/` folders exist, contain `.json` files, and include every file referenced in `scenario_configs`.
2. **Layer 2 — Syntax & Secret Hygiene:** Parses UTF-8 (with or without Windows BOM) JSON with exact line/column reporting, and **blocks plaintext secrets** (`password`, `secret`, `private_key`, `api_key`, `access_token`, or embedded URI passwords) fail-closed (`SECURITY_VIOLATION_SECRET_IN_CONFIG`).
3. **Layer 3 — Schema & Anti-Smuggling:** Checks all typed `storage` settings, scenario schemas, provider manifests, and notification templates (rejecting completion wording such as `"completed"`, `"resolved"`, or `"settled"` inside pending templates).
4. **Layer 4 — Cross-File Integrity & Cycle Safety:** Verifies policies and workflows reference valid template IDs, registered participants/verifiers, and valid playbook actions; runs 3-color DFS cycle detection on every workflow graph; and seals a SHA-256 provenance digest (`config_digest`).

---

## 5. Database Persistence, Credentials & Trace Inspection (Windows, Apple MacBook & Linux)

### Choosing the Right Database Mode

All four storage backends are supported directly without manual driver installation (SQLite, PostgreSQL 15+, and MySQL 8.0+ drivers are all bundled in the standard standalone release package). An external database service is required **only** if you choose PostgreSQL or MySQL:

| Backend | Best For | External Database Service Required? | Extra Libraries / Drivers Needed? | Data Persists After Exit? | Default Trace Destination (`trace_sink: "auto"`) |
| :--- | :--- | :---: | :---: | :---: | :--- |
| **`memory`** *(default)* | Quick offline demos, zero-footprint evaluation | **No** | **None** (built in) | No | Local `output/` folder (JSON) |
| **`sqlite`** | Single-user desktop evaluation with full local audit history | **No** | **None** (built in) | Yes (`.db` file) | Both DB (`run_traces`) & `output/` folder |
| **`postgresql`** | Production teams, concurrent workers, cloud DBs (AWS RDS, GCP Cloud SQL, Azure, Neon, Supabase) | **Yes** — running PostgreSQL 15+ server (local or cloud) | **None** (built into Enterprise profile) | Yes | DB (`run_traces` table) |
| **`mysql`** | Production teams on MySQL 8.0+ InnoDB (local or cloud RDS/Cloud SQL/Azure) | **Yes** — running MySQL 8.0+ InnoDB server (local or cloud) | **None** (built into Enterprise profile) | Yes | DB (`run_traces` table) |

### Connecting to PostgreSQL or MySQL Step by Step (Menu `[9]`)

**Before you start**

1. **Confirm drivers are available (built into the standalone release package):** Standalone release packages (`rollback-control_vX.Y.Z-windows-x64-enterprise.zip`, `rollback-control_vX.Y.Z-macos-arm64-enterprise.dmg`, `rollback-control_vX.Y.Z-macos-x86_64-enterprise.dmg`, or `rollback-control_vX.Y.Z-linux-x86_64-enterprise.tar.gz`) include PostgreSQL and MySQL drivers out of the box. Select menu `[2]` (Run System Health & Config Check) to verify: `[PASS] Database Drivers: PostgreSQL ready ... | MySQL ready ...`. (If you use the Python wheel instead, install it with its database drivers: `pip install "rollback_control-X.Y.Z-py3-none-any.whl[db]"`.)
2. **Have your database details ready:** the server name (host), port, the name of the database to use, your username, and your password. The database itself does **not** have to exist yet; the wizard can create it for you if your user is allowed to create databases.
3. **Optional:** save your password in an environment variable so you do not have to type it every time (see [How to Supply Database Passwords Safely](#how-to-supply-database-passwords-safely-3-tier-credential-ladder) below).

**The wizard's questions** (PostgreSQL and MySQL)

| Question | What to Enter | Default |
| :--- | :--- | :--- |
| `Database host` | `localhost` if the database runs on this computer; otherwise the server name, e.g. `db.example.com` | `localhost` |
| `Database port` | A whole number from `1` to `65535` | `5432` (PostgreSQL) / `3306` (MySQL) |
| `Database name` | The database to use; it is created in step 7 if it does not exist yet | `rollback_control` |
| `Database username` | Your database login name | `rollback_user` |
| `SSL/TLS mode` | `disable`, `allow`, `prefer`, `require`, `verify-ca` or `verify-full`. Use **`require`** (or stricter) for cloud databases. | `prefer` |
| `Trace storage` | **`auto`** = run reports are stored in the database only; **`both`** = in the database **and** as JSON files in `output/` | `auto` |

**Steps**

1. Launch `rollback_control` (double-click the application, or run it with no arguments).
2. Type **`9`** and press **Enter** (`Configure Database Backend`).
3. Choose **`[3]`** PostgreSQL 15+ or **`[4]`** MySQL 8.0+. (`[1]` In-Memory SQLite and `[2]` Local SQLite File need no server; `[C]` cancels.)
4. Answer each question (see *The wizard's questions* above). Pressing **Enter** accepts the value shown in `[brackets]`. If you are changing the settings of the database you already use, the brackets show your saved values, so you only retype what changes.
   An answer that is not allowed is explained immediately (`[INVALID INPUT] ...`) and the same question is asked again. Press **Ctrl+C** at any question to cancel without changing anything.
5. Check the summary and type **`y`** (`n` discards everything). The settings are saved to `runtime.json` after the connection test in the next steps succeeds; **your password is never saved to any file**.
6. **Password.** The application now logs in to your server:
   - If a saved password is found, you are told where it comes from, never the password itself, and you choose whether to use it:
     ```text
     [PASSWORD FOUND] A password for MySQL user 'alice' on localhost is already available on this system: environment variable ROLLBACK_CONTROL_DB_PASSWORD_MYSQL.
       [1] Continue with this password
       [2] Enter a different password (used for this session only; the stored value is not changed)
     Select [1-2] [1]:
     ```
   - Otherwise you are asked to type it. Nothing appears on screen while you type; this is normal:
     ```text
     Password for MySQL user 'alice' on localhost [hidden, not saved to disk]:
     ```
   - If the server rejects the password, you see `[LOGIN FAILED] ...` and can try again (3 attempts in total). A saved password that was rejected is not offered again.
   - Press **Ctrl+C** to cancel: nothing is saved and your previous database stays active.
7. **Database.** If the database does not exist yet, you are asked before anything is created:
   ```text
   [DATABASE NOT FOUND] Database 'rollback_control' does not exist on localhost:3306.
   Create database 'rollback_control' now? Existing databases are never modified. [y/n]:
   ```
   Type **`y`** to create it (`[CREATED] ...`). If you type `n`, or your user may not create databases (`[PERMISSION DENIED] ...`), the exact SQL command to give your database administrator is shown.
   If the database cannot be used yet (wrong password, server offline, missing driver, database not created), nothing has been saved and you choose what to do:
   ```text
   The new settings are not saved yet.
     [1] Edit these settings
     [2] Save them anyway (for example, when the database server is offline right now)
     [3] Keep the previous database settings
   Select [1-3] [3]:
   ```
8. **Done.** A successful connection ends with:
   ```text
   [CONNECTED] MySQL database 'rollback_control' on localhost:3306 is ready (20 tables). Existing data is preserved.
   The password is kept in memory for this session only and is cleared when you quit.
   ```
   The 20 tables are created automatically the first time, and existing data is never deleted. Every later menu action reuses the password without asking again until you quit with **`Q`**. The next time you start the application, you are asked again (or offered the saved password).

> **Running from the source code?** In a clone or source download of the project, menu `[9]` saves to `runtime.local.json` instead of the shared `runtime.json`, and the application uses that file automatically from then on. Git ignores it, so your settings stay on your computer. The packaged Windows, macOS and Linux applications always use `runtime.json`.

> **Local SQLite File (`[2]`):** the wizard asks only for the file path (default `./output/rollback_control.db`). The file and its folder are created if missing (`[CREATED] ...`); an existing file is reused without changes (`[FOUND] ...`).

### Switching Between Saved Connections

Every PostgreSQL or MySQL connection you save is remembered, so menu `[9]` lists it the next time:

```text
Or switch to a saved connection (passwords are never saved):
  [S1] MySQL       alice@localhost:3306/rollback_control_db  (current)
  [S2] MySQL       alice@localhost:3306/rollback_test_db
  [S3] PostgreSQL  alice@localhost:5432/rollback_control_db
  [D] Delete a saved connection
```

- **Switch:** type `S2` and press **Enter**. The connection is tested first, then becomes the current database. This works between MySQL and PostgreSQL in either direction, and between two databases of the same kind.
- **Add another one:** choose `[3]` or `[4]` and type different details. The earlier connection stays in the list.
- **Delete:** type `D` and the number. Only the remembered details are removed, never the database. The current database cannot be deleted; switch to another one first.
- **Your data stays where it is:** switching does not copy or delete records. Run reports stored in MySQL remain in MySQL when you switch to PostgreSQL.

---

### One Database per Workspace

Refunds and disputes saved in one database are invisible in another. If a workspace changed its database between two runs, a payment that was already refunded could be refunded again. Therefore a workspace stays on the database of its first run:

- The first run with a SQLite file, PostgreSQL or MySQL records that database in `rollback_control.database.json`, next to `runtime.json`. The file contains no username and no password. In-memory runs record nothing and are always allowed.
- A later run that would use another database stops with `[DATABASE LOCKED]` and exit code `1`, before anything is written. It does not matter whether the other database comes from `--db`, `--storage-backend`, `ROLLBACK_CONTROL_DB_DSN`, `ROLLBACK_CONTROL_DB_BACKEND` or an edited `runtime.json`.
- `validate-config` reports the same problem and exits with `1`. `doctor` only warns, so that you can test a new database first. `traces list`, `show` and `export` can still read another database.
- **To change the database for good, use menu `[9]`.** It names the old database, warns that its refunds and disputes will not be visible in the new one, and asks you to confirm.
- A different user, or `localhost` instead of `127.0.0.1`, is still the same database. Any other server name counts as a different database, even if it leads to the same server.

**Limits:** the record protects one workspace folder. It does not cover two separate installations, runs without a workspace (built-in defaults), or Python code that calls the engine directly. Do not delete the file: the next run would record whichever database it uses.

---

### How to Supply Database Passwords Safely (3-Tier Credential Ladder)

`rollback_control` **forbids** saving database passwords inside `runtime.json` (`SECURITY_VIOLATION_SECRET_IN_CONFIG`). For PostgreSQL and MySQL, the password comes from one of these three places, checked in this order:

#### Tier 1: Operating System Environment Variable (Recommended)

**Which variable name to use.** Use the name for your database. If several are set, the first one found in this order is used (a complete connection address in `ROLLBACK_CONTROL_DB_DSN` is also supported):

| Database | 1st | 2nd (shared by both databases) | 3rd (standard client variable) |
|---|---|---|---|
| **MySQL** | `ROLLBACK_CONTROL_DB_PASSWORD_MYSQL` | `ROLLBACK_CONTROL_DB_PASSWORD` | `MYSQL_PWD` |
| **PostgreSQL** | `ROLLBACK_CONTROL_DB_PASSWORD_POSTGRESQL` | `ROLLBACK_CONTROL_DB_PASSWORD` | `PGPASSWORD` |

- **Using both databases with different passwords?** Set `ROLLBACK_CONTROL_DB_PASSWORD_MYSQL` **and** `ROLLBACK_CONTROL_DB_PASSWORD_POSTGRESQL`. Whichever database you connect to uses its own variable and never reads the other one's.
- **Using only one database?** Either its own name or the shared `ROLLBACK_CONTROL_DB_PASSWORD` works.
- If your administrator set a custom name in `storage.password_env` in `runtime.json`, that name is checked first.
- In the interactive menu you are always told which variable was found and asked whether to use it or type a different password (see step 6 above).

**Set it permanently (needed when you start the application by double-clicking it).** A variable set only inside one Terminal or PowerShell window is **not** visible to an application you double-click.

- **Windows, without commands:** open **Start**, search for **environment variables**, choose **Edit environment variables for your account**, click **New...** under *User variables*, enter the variable name (e.g. `ROLLBACK_CONTROL_DB_PASSWORD_MYSQL`) and your password as the value, then click **OK** twice.
- **Windows PowerShell** (the password is not shown on screen or kept in the command history):
  ```powershell
  $p = Read-Host "MySQL password" -AsSecureString
  [Environment]::SetEnvironmentVariable("ROLLBACK_CONTROL_DB_PASSWORD_MYSQL", [Runtime.InteropServices.Marshal]::PtrToStringBSTR([Runtime.InteropServices.Marshal]::SecureStringToBSTR($p)), "User")
  ```
  For PostgreSQL, use `ROLLBACK_CONTROL_DB_PASSWORD_POSTGRESQL` instead. To remove it later: `[Environment]::SetEnvironmentVariable("ROLLBACK_CONTROL_DB_PASSWORD_MYSQL", $null, "User")`.
- **Apple MacBook:** open your shell settings file in TextEdit:
  ```bash
  touch ~/.zshrc && open -e ~/.zshrc
  ```
  Add this line (with your password), save, then restrict the file so other users of the Mac cannot read it:
  ```bash
  export ROLLBACK_CONTROL_DB_PASSWORD_MYSQL="your_mysql_password"
  ```
  ```bash
  chmod 600 ~/.zshrc
  ```
  On macOS, variable names are case-sensitive: type them in capital letters exactly as shown. To remove it later, delete the line.
- **Linux:** open your shell settings file (`~/.bashrc`, or `~/.zshrc` if you use `zsh`) in a text editor:
  ```bash
  nano ~/.bashrc
  ```
  Add this line at the end (with your password) and save:
  ```bash
  export ROLLBACK_CONTROL_DB_PASSWORD_MYSQL="your_mysql_password"
  ```
  Then restrict the file so other users of the computer cannot read it:
  ```bash
  chmod 600 ~/.bashrc
  ```
  Variable names are case-sensitive. Start the application from a new terminal window. To remove it later, delete the line.

**After setting or changing a variable, close the application and start it again** (on Windows, also close any open PowerShell or Command Prompt window; on macOS and Linux, open a new terminal window). Programs that were already running do not see the change.

> **Shared computer?** A permanent variable is stored unencrypted in your user profile. On a computer that other people use, skip it and type the password when asked (Tier 3) instead.

**For one terminal window only** (useful for scripts and one-off command-line runs; the variable disappears when the window closes):

- **Windows PowerShell:**
  ```powershell
  $env:ROLLBACK_CONTROL_DB_PASSWORD_MYSQL = "your_mysql_password"
  .\rollback-control.exe doctor
  ```
- **Windows Command Prompt (`cmd.exe`):**
  ```cmd
  set ROLLBACK_CONTROL_DB_PASSWORD_MYSQL=your_mysql_password
  rollback-control.exe doctor
  ```
- **Apple MacBook & Linux (Terminal — `zsh` / `bash`):**
  ```bash
  export ROLLBACK_CONTROL_DB_PASSWORD_MYSQL="your_mysql_password"
  ./rollback-control doctor
  ```

For PostgreSQL, replace `ROLLBACK_CONTROL_DB_PASSWORD_MYSQL` with `ROLLBACK_CONTROL_DB_PASSWORD_POSTGRESQL`.

#### Tier 2: Workspace-Local `.env` File (Convenient for Repeated Local Runs)
Create a plain-text file named `.env` in the **same folder as your `runtime.json`**. It accepts the same variable names, checked in the same order:

```ini
# Saved next to runtime.json — NEVER share this file or commit it to version control
ROLLBACK_CONTROL_DB_PASSWORD_MYSQL=your_mysql_password
ROLLBACK_CONTROL_DB_PASSWORD_POSTGRESQL=your_postgres_password
```

- The built-in `.env` parser supports `#` comments, `KEY=VALUE`, `export KEY=VALUE`, and quoted values.
- A variable set in your operating system (Tier 1) wins over the same name in `.env`.
- **Apple MacBook & Linux Security Step:** Restrict file permissions so other users of the computer cannot read it:
  ```bash
  chmod 600 /path/to/your_workspace/.env
  ```
  *(If permissions are wider than `0600`, `rollback_control` displays a helpful warning reminder.)*

#### Tier 3: Interactive Masked Password Prompt (Easiest for Non-Technical Users)
If no environment variable or `.env` entry is found, the application asks for the password with hidden typing: nothing is shown on screen while you type, and nothing is written to disk. In the interactive menu, the password is checked by logging in (3 attempts), then kept in memory until you quit, so you type it once per session.

> **Automatic Redaction Guarantee:** Passwords are automatically masked as `user:***@host` before appearing in terminal banners, structured logs, `config.json`, or `run_traces`.

---

### Step-by-Step Database Examples (Windows, Apple MacBook & Linux)

#### Example 1: Persistent Local SQLite File (No External Database Service Required)

**Windows (PowerShell):**
```powershell
# Run S01 and persist all 18 audit tables + run trace to a local .db file
.\rollback-control.exe demo --scenario S01 --db .\output\rollback_control.db

# Re-running against the same DB safely advances execution_id (exec_pay_01 -> exec_pay_01_run2)
# so previous audit history is never overwritten!
.\rollback-control.exe demo --scenario S01 --db .\output\rollback_control.db

# List, inspect, and export stored run traces
.\rollback-control.exe traces list --db .\output\rollback_control.db
.\rollback-control.exe traces show <run_id> --db .\output\rollback_control.db
.\rollback-control.exe traces export <run_id> --db .\output\rollback_control.db --out .\output
```

**Apple MacBook & Linux (Terminal):**
```bash
./rollback-control demo --scenario S01 --db ./output/rollback_control.db
./rollback-control traces list --db ./output/rollback_control.db
./rollback-control traces show <run_id> --db ./output/rollback_control.db
./rollback-control traces export <run_id> --db ./output/rollback_control.db --out ./output
```

#### Example 2: PostgreSQL 15+ (Requires a Running Local or Cloud PostgreSQL Service)
*(Prerequisite: Your PostgreSQL 15+ server must be running and the target database, e.g. `rollback_control`, must exist; if it does not, create it once with menu `[9]` (see above) or ask your database administrator. With `auto_migrate: true`, all 20 tables, 2 immutability triggers, and 9 indexes are created automatically on first run under a safe `pg_advisory_xact_lock`.)*

**Windows (PowerShell):**
```powershell
$env:ROLLBACK_CONTROL_DB_PASSWORD_POSTGRESQL = "your_postgres_password"

# 1. Verify connectivity and 20-table schema
.\rollback-control.exe doctor --db postgresql://rollback_user@localhost:5432/rollback_control

# 2. Run a scenario (writes trace to PostgreSQL run_traces table)
.\rollback-control.exe demo --scenario S01 --db postgresql://rollback_user@localhost:5432/rollback_control

# 3. Inspect or export traces from PostgreSQL
.\rollback-control.exe traces list --db postgresql://rollback_user@localhost:5432/rollback_control
.\rollback-control.exe traces export <run_id> --db postgresql://rollback_user@localhost:5432/rollback_control --out .\output
```

**Apple MacBook & Linux (Terminal):**
```bash
export ROLLBACK_CONTROL_DB_PASSWORD_POSTGRESQL="your_postgres_password"
./rollback-control doctor --db postgresql://rollback_user@localhost:5432/rollback_control
./rollback-control demo --scenario S01 --db postgresql://rollback_user@localhost:5432/rollback_control
./rollback-control traces list --db postgresql://rollback_user@localhost:5432/rollback_control
```
*(For cloud PostgreSQL such as AWS RDS, GCP Cloud SQL, Azure, Neon, or Supabase, set `"ssl_mode": "require"` in `runtime.json` via Menu `[9]`, or append `?sslmode=require` to your URI.)*

#### Example 3: MySQL 8.0+ InnoDB (Requires a Running Local or Cloud MySQL Service)
*(Prerequisite: Your MySQL 8.0+ InnoDB server must be running and the target database must exist; if it does not, create it once with menu `[9]` (see above) or ask your database administrator. With `auto_migrate: true`, all 18 InnoDB tables, 2 triggers, and 9 indexes are created automatically under MySQL's `GET_LOCK` advisory lock with `utf8mb4` and `STRICT_TRANS_TABLES`.)*

**Apple MacBook & Linux (Terminal):**
```bash
export ROLLBACK_CONTROL_DB_PASSWORD_MYSQL="your_mysql_password"

# 1. Verify connectivity and 20-table schema
./rollback-control doctor --db mysql://rollback_user@localhost:3306/rollback_control

# 2. Run a scenario (use --trace-sink both to save to BOTH MySQL and local output/ JSON)
./rollback-control demo --scenario S01 --db mysql://rollback_user@localhost:3306/rollback_control --trace-sink both

# 3. Inspect stored traces in MySQL
./rollback-control traces list --db mysql://rollback_user@localhost:3306/rollback_control
./rollback-control traces show <run_id> --db mysql://rollback_user@localhost:3306/rollback_control
```

**Windows (PowerShell):**
```powershell
$env:ROLLBACK_CONTROL_DB_PASSWORD_MYSQL = "your_mysql_password"
.\rollback-control.exe doctor --db mysql://rollback_user@localhost:3306/rollback_control
.\rollback-control.exe demo --scenario S01 --db mysql://rollback_user@localhost:3306/rollback_control --trace-sink both
.\rollback-control.exe traces list --db mysql://rollback_user@localhost:3306/rollback_control
```

---

### Understanding Generated Output Reports & Trace Files

Depending on `storage.trace_sink` (`auto`, `db`, `disk`, `both`), every scenario or playbook run produces auditable, self-contained artifacts:

1. **Disk Output (`output/<scenario>_<execution_id>_<UTC_timestamp>_<short_id>/`):**
   - **`config.json`** — The exact resolved scenario inputs (with any DB credentials redacted). Replay any historical run identically using `--config <path/to/config.json>`.
   - **`<scenario>_trace.json`** — Complete timeline of controller decisions, Gate 1 / Gate 2 states, obligation transitions, credit exposure numbers, and a **`provenance`** block (`run_id`, `timestamp_utc`, `package_version`, `commit`, `commit_source`, `config_source`, `config_sha256`, `storage_backend`, `runtime_config_digest`).
2. **Database Output (`run_traces` Table):**
   - Stores `run_id`, `tenant_id`, `execution_id`, `scenario_slug`, `status`, redacted `config_snapshot`, `provenance`, and full `trace_payload` atomically inside SQLite, PostgreSQL, or MySQL.
   - Filterable from the CLI:
     - Windows: `.\rollback-control.exe traces list --tenant tenant_mkt --scenario s01 --limit 10`
     - macOS / Linux: `./rollback-control traces list --tenant tenant_mkt --scenario s01 --limit 10`
   - *(Note: `traces show` and `traces export` require a persistent database and exit with error code `1` against an ephemeral `:memory:` database; `traces list` prints the disk `output/` notice and exits `0`.)*

| Command | Generated Disk Path (under `output/`) or DB `run_traces` Entry |
| :--- | :--- |
| `demo --scenario S01` | `s01_<exec_id>_<ts>_<id>/dispute_overlap_trace.json` + `config.json` |
| `demo --scenario S02` | `s02_<exec_id>_<ts>_<id>/s02_reassignment_trace.json` + `config.json` |
| `demo --scenario S14` | `s14_<exec_id>_<ts>_<id>/s14_trace.json` + `config.json` |
| `demo --scenario S24` | `s24_<exec_id>_<ts>_<id>/s24_trace.json` + `config.json` |
| `run --workflow S05` | `s05_<exec_id>_<ts>_<id>/s05_playbook_trace.json` + `config.json` |
| `verify --suite acceptance` | `acceptance_verification.json` (plus `ablation_results.json` & scenario trace folders) |
| `verify --suite ablations` | `ablation_results.json` |
| `verify --suite benchmarks` / `benchmark` | `baseline_comparison.json` |

---

## 6. Running Scenarios, Customizing Inputs & Building No-Code Playbooks

### Complete Command-Line Reference

> **Executable Name by Platform:**
> - **Windows PowerShell:** replace `rollback-control` below with `.\rollback-control.exe`
> - **Windows Command Prompt (`cmd.exe`):** replace with `rollback-control.exe`
> - **Apple MacBook & Linux (Terminal):** replace with `./rollback-control`
>
> Use your actual file name, as explained in [Typing Commands](#typing-commands-use-your-actual-file-name).

```text
# Global flags (place BEFORE the subcommand)
rollback-control --version
rollback-control --runtime ./my_workspace/runtime.json <subcommand>

# Workspace setup & diagnostics
rollback-control init [--dir <in>] [--out-dir <out>] [--runtime-out <file>] [--repair | --force]
rollback-control validate-config
rollback-control doctor [--db <path_or_uri>] [--storage-backend <memory|sqlite|postgresql|mysql>]

# Built-in scenarios (all run offline in mock mode with zero external credentials)
rollback-control demo --scenario S01 --mode mock --config input/configs/s01_dispute_overlap.json
rollback-control demo --scenario S01 --mode mock --config input/configs/s01_with_issuer_posting.json
rollback-control demo --scenario S02 --mode mock --config input/configs/s02_reassignment.json
rollback-control demo --scenario S02 --mode mock --config input/configs/s02_gateway_handover.json
rollback-control demo --scenario S14 --mode mock --config input/configs/s14_compensation.json
rollback-control demo --scenario S24 --mode mock --config input/configs/s24_stale_invalidation.json

# Declarative no-code custom workflow playbooks
rollback-control run --workflow S05 --mode mock

# Inspect / export database-stored traces
rollback-control traces list [--tenant <id>] [--execution <id>] [--scenario <slug>] [--limit 25] [--db <uri>]
rollback-control traces show <run_id> [--db <uri>]
rollback-control traces export <run_id> [--out ./output] [--db <uri>]

# Held-credit reviews waiting for a reviewer, or with credits after the close to acknowledge (read-only)
rollback-control reviews list [--tenant <id>] [--state OPEN|APPROVED|REJECTED|CLOSED_BY_POSTING|ALL] [--limit 50] [--db <uri>]
rollback-control reviews show <review_id> --tenant <id> [--db <uri>]

# Automated verification & benchmarks
rollback-control verify --suite all         # choices: acceptance, ablations, benchmarks, all
rollback-control benchmark [--out ./output]
```

#### Summary of CLI Flags

| Flag | Applies To | Default | Purpose |
| :--- | :--- | :--- | :--- |
| `--runtime` | Global *(before subcommand)* | Auto-discovered | Explicit path to a specific `runtime.json` workspace file. |
| `--scenario` / `--workflow` | `demo` / `run` | *(required)* | Case-insensitive ID: `S01` (`DISPUTE_OVERLAP`, `SCENARIO_1`), `S02` (`REASSIGNMENT`, `SCENARIO_2`), `S14`, `S24`, `S05`, or any custom workflow ID in `input/workflows/`. |
| `--mode` | `demo`, `run` | `mock` | Execution mode (`mock` runs fully offline with zero external credentials). |
| `--config` | `demo`, `run` | From `runtime.json` | Path or bare filename (checked in current folder first, then active `input/configs/`) of a scenario JSON config. |
| `--db` | `doctor`, `demo`, `run`, `traces`, `reviews` | From `runtime.json` | Override DB path or URI (`:memory:`, `./output/app.db`, `postgresql://...`, `mysql://...`). |
| `--storage-backend` | `doctor`, `demo`, `run`, `traces`, `reviews` | From `runtime.json` | Override storage backend (`memory`, `sqlite`, `postgresql`, `mysql`); takes precedence over `ROLLBACK_CONTROL_DB_DSN` and resets stale `dsn`/`port` when switching backends. |
| `--trace-sink` | `demo`, `run` | From `runtime.json` (`auto`) | Override trace destination (`auto`, `db`, `disk`, `both`); `db` is rejected fail-closed with ephemeral `:memory:` storage so traces are not lost on exit. |
| `--out` | `demo`, `run`, `verify`, `benchmark`, `traces export` | `output/` | Override destination directory for local JSON artifacts. |

---

### Detailed Walkthrough of All Five Executable Scenarios

#### Scenario Summary Matrix

| Scenario | Config / Workflow File | Real-World Event Simulated | Key Verified Outcome |
| :--- | :--- | :--- | :--- |
| **S01 (Default)** | `input/configs/s01_dispute_overlap.json` | $400 USD refund times out (`UNKNOWN`), cardholder opens $400 bank dispute, worker restarts with fresh token | Duplicate refund blocked (`EXISTING_REUSED`); $800 overlap retained; retry withheld; processor ARN keeps obligation `OPEN`; completion blocked (`1` pending delivery) |
| **S01 (Final Posting)** | `input/configs/s01_with_issuer_posting.json` | €750 EUR refund + dispute overlap, followed by verified `FINAL` issuer bank posting | `VERIFIER_ISSUER_POSTING_FINAL` resolves `PAYMENT_REFUND_OBLIGATION` and unlocks completion notice (`2` deliveries); `DISPUTE_MUTUAL_EXCLUSION` remains `ACTIVE` |
| **S02** | `input/configs/s02_reassignment.json` | 3-resource employee offboarding reassignment; partial witness (1/3) submitted + ops ticket created + optional native-fence closure | Partial witness rejected (`PARTIAL_WITNESS_MISSING_SUBJECT`); ops ticket allows pending notice only; completion delivered only after full-set tombstone proof |
| **S02 (Gateway Handover)** | `input/configs/s02_gateway_handover.json` | Payment version of S02: a gateway API key, webhook endpoint and merchant account need a new owner | Same checks and result as S02; the names are labels only, so never put a real key in this file |
| **S14** | `input/configs/s14_compensation.json` | Host account credited +$150 (`v7->v8`), then concurrent -$50 cleaning fee posts (`v8->v9`, $1,100) before rollback | Conditional rollback (`If-Match: 8`) returns `412`; cleaning fee preserved at $1,100; obligation retained in `CONFLICT_BLOCKED`; ops ticket qualifies pending notice only |
| **S24** | `input/configs/s24_stale_invalidation.json` | Pending notice queued at `auth_rev=3`; operator completes manual -$150 recovery (`v9->v10`, $950) before delayed queue worker claims | Recovery resolves obligation and bumps `auth_rev` (`3->4`); Gate 2 marks queued notice `STALE_BLOCKED`; **0** ghost messages sent |
| **S05 (Custom Playbook)** | `input/workflows/s05_custom_playbook.json` | Code-free organization workflow: $500 refund timeout + bank dispute + early completion attempt + risk-desk escalation + `FINAL` bank posting | Refund sent only after its `CUSTOMER_CREDIT` obligation is registered (strict mode); early completion blocked; pending notice delivered; a `FINAL` posting of exactly the instructed $500 resolves the obligation and delivers the final completion notice — all driven by plain JSON |

---

#### Scenario S01: Marketplace Refund Timeout, Bank Dispute Overlap & Final Issuer Posting

```mermaid
sequenceDiagram
    autonumber
    participant Coord as CoordinatorLedger
    participant GW as Gate 1-2 and Gateway
    participant Proc as Payment Processor
    participant Bank as Issuer Bank Authority
    participant User as Cardholder Email

    Note over Coord: t=0s - Compile workflow (PAYMENT_REFUND_OBLIGATION OPEN) and init cap $400
    Coord->>GW: t=1s - Authorize and claim refund occ_refund_901 (PARTICIPANT_GUARDED)
    GW->>Proc: Dispatch $400 refund (idemp_ref_101)
    Note over Coord: t=10s - Timeout records remote_effect_state UNKNOWN and outcome_state UNKNOWN
    Bank-->>Coord: t=50s - Signed bank dispute ($400) retains $800 overlap, DISPUTE_MUTUAL_EXCLUSION ACTIVE
    Coord->>GW: t=55s - Restarted worker sends fresh token for occ_refund_901
    GW-->>Coord: EXISTING_REUSED (dispatch_state DISPATCHED, 0 duplicate refunds)
    Coord->>Coord: t=58s - dispatch_automatic_retry WITHHELD (retention expired, dispute block, revision drift)
    Coord->>GW: t=58s - Negative checks block premature completion and smuggled freeform field
    GW->>User: t=58s - Verified ticket_001 qualifies TPL_REFUND_INVESTIGATION_PENDING_V1 (delivery 1)
    Coord->>Proc: t=65s - reconcile_uncertain_occurrence confirms SUCCEEDED + ARN (obligation stays OPEN)
    alt Final issuer posting disabled (default $400 USD) or PROVISIONAL
        Coord->>GW: Attempt completion - BLOCKED_BY_ORIGINAL_OBLIGATION (total deliveries 1)
    else Final issuer posting enabled and FINAL (EUR 750 variant)
        Bank-->>Coord: t=75s - Signed FINAL issuer posting resolves PAYMENT_REFUND_OBLIGATION
        GW->>User: TPL_COMPLETION_NOTICE_V1 DELIVERED (total deliveries 2, dispute lock stays ACTIVE)
    end
```

---

#### Scenario S02: Accountable Multi-Resource Reassignment Handoff

```mermaid
sequenceDiagram
    autonumber
    participant Coord as Coordinator and Compiler
    participant Ops as Work Item Service
    participant Gate1 as Gate 1 and Gate 2
    participant Fence as Native Fenced Inventory
    participant Lead as Ops Lead Email

    Note over Coord: t=0s - Compile ALL_SUBJECTS_MATCH over N resources (REASSIGNMENT_ORIGINAL_OBLIGATION OPEN)
    Coord->>Coord: Test partial witness (1 of N resources) - REJECTED (PARTIAL_WITNESS_MISSING_SUBJECT)
    Gate1->>Ops: t=10s - Create work item ticket_001 (owner q7_owner) via Gateway
    Note over Coord: VERIFIER_WORK_ITEM_HANDOFF qualifies edge_handoff_status while original obligation stays OPEN
    Coord->>Gate1: Negative check on send_completion_notification - REJECTED (BLOCKED_BY_ORIGINAL_OBLIGATION)
    Gate1->>Lead: t=15s - Dispatch TPL_REASSIGNMENT_PENDING_V1 (deadline capped to min of token and witness expiry)
    opt include_reassignment_resolution is true
        Fence-->>Coord: t=30s - Signed full-set evidence with native_rejection_tombstone true
        Note over Coord: VERIFIER_RESOURCE_REASSIGNMENT resolves REASSIGNMENT_ORIGINAL_OBLIGATION
        Gate1->>Lead: Authorize, claim, and deliver TPL_COMPLETION_NOTICE_V1
    end
```

---

#### Scenario S14: Conditional Compensation (`If-Match` 412) & Retained Recovery Obligation

```mermaid
sequenceDiagram
    autonumber
    actor Host as Host Account
    participant Coord as Coordinator and Compensation
    participant Ops as Work Item Service
    participant Gate1 as Gate 1-2 and Gateway
    participant Owner as Host Owner Email

    Note over Coord: t=0s - Compile graph (HOST_RECOVERY_OBLIGATION OPEN, auth_rev 1, host v7 at $1000)
    Note over Coord: t=1s - Seal immutable PreDispatchInversePlan (prestate v7, inverse delta -$150)
    Gate1->>Host: Forward conditional_update (If-Match 7, +$150) returns 200 OK (v8, $1150)
    Note over Host: t=20s - Intervening -$50 cleaning fee updates host from v8 to v9 ($1100)
    Coord->>Host: t=30s - execute_conditional_compensation sends If-Match 8, delta -$150
    Host-->>Coord: 412 Precondition Failed (observed v9, $1100 preserved)
    Note over Coord: recovery_state CONFLICT, HOST_RECOVERY_OBLIGATION CONFLICT_BLOCKED (auth_rev 1 to 2)
    Gate1->>Ops: t=35s - Create ticket_001 (owner billing_ops_q7) and qualify edge_status (auth_rev 2 to 3)
    Coord->>Gate1: Negative check on send_completion_notification - REJECTED (BLOCKED_BY_ORIGINAL_OBLIGATION)
    Gate1->>Owner: t=40s - Authorize, claim, and deliver TPL_HOST_ADJUSTMENT_PENDING_V1 from immutable bytes
```

---

#### Scenario S24: Invalidation of Stale Queued Message Before Gate 2 Dispatch

```mermaid
sequenceDiagram
    autonumber
    participant Coord as CoordinatorLedger
    participant Gate1 as Gate 1 and Outbox
    participant Ops as Billing Operator
    participant Ver as VERIFIER_HOST_RECOVERY
    participant Gate2 as Gate 2 Claim
    participant Owner as Host Owner Email

    Note over Coord: t=35s - Conflict at v9 ($1100), ticket_001 verified and edge_status_s24 qualified (auth_rev 3)
    Coord->>Gate1: t=40s - Authorize TPL_HOST_ADJUSTMENT_PENDING_V1 as outbox UNCLAIMED (auth_rev 3, deadline 100s)
    Ops->>Ver: t=45s - Manual -$150 recovery (v9 to v10, $950) with signed if_match_version_verified evidence
    Ver-->>Coord: resolve_original_obligation sets HOST_RECOVERY_OBLIGATION RESOLVED (auth_rev 3 to 4)
    Note over Gate2: t=50s - Delayed worker calls gate2_claim for occ_host_pending_s24
    Gate2->>Gate1: Atomic recheck detects stored auth_rev 3 differs from current auth_rev 4 (and obligation RESOLVED)
    Gate2->>Gate1: Transition UNCLAIMED to STALE_BLOCKED (REVISION_GUARD_FAILED)
    Gate2--xOwner: Wire dispatch permanently suppressed (0 ghost notices delivered)
```

---

### Input Configuration Field Reference (`input/configs/*.json`)

All scenario configs accept UTF-8 (with or without Windows BOM) and ignore top-level `_` comment keys. Unknown fields, booleans/floats where integers are required, unsafe identifiers (must match `^[A-Za-z0-9_.:@-]{1,64}$`), and out-of-order timelines are rejected fail-closed.

#### S01 (`s01_dispute_overlap.json` / `s01_with_issuer_posting.json`)

| Field | Default | Description & Rules |
| :--- | :--- | :--- |
| `tenant_id`, `execution_id`, `db_path` | `"tenant_mkt"`, `"exec_pay_01"`, `":memory:"` | Execution scope and optional storage override. |
| `payment_id`, `currency`, `destination_scope` | `"pay_tx_901"`, `"USD"`, `"cardholder_acct_901"` | Payment and cardholder identifiers (safe identifier rules apply). |
| `original_amount`, `refund_amount`, `max_allowable_credit` | `400`, `400`, `400` | Positive integers; `refund_amount <= max_allowable_credit` (partial refunds supported). |
| `dispute_id`, `dispute_amount` | `"disp_chrg_888"`, `400` | Bank chargeback identifier and positive integer amount. |
| `idempotency_key`, `idempotency_retention_sec`, `refund_occurrence_id` | `"idemp_ref_101"`, `60`, `"occ_refund_901"` | Deduplication key, retention window (`>= 1` sec), and logical occurrence ID. |
| `dispatch_time` .. `reconciliation_time` | `1`, `10`, `50`, `55`, `58`, `65` | Non-negative integers in order: `dispatch <= timeout <= dispute <= restart <= retry_check <= reconciliation`. |
| `remaining_delay_bound_sec`, `safety_margin_sec`, `clock_drift_rho` | `5.0`, `1.0`, `0.0001` | Retry acceptance interval parameters (`>= 0`, `>= 0`, `0 <= rho < 1`). |
| `include_final_issuer_posting`, `issuer_posting_time`, `issuer_posting_finality` | `false`, `75`, `"FINAL"` | Optional bank settlement route (`"FINAL"` resolves `PAYMENT_REFUND_OBLIGATION`; `"PROVISIONAL"` keeps it `OPEN`). |
| `witness_valid_until`, `token_expiry` | `120`, `120` | Positive integers, both strictly `> retry_check_time`. |
| `trace_reference_value`, `assigned_owner`, `recipient` | `"arn_74928100421"`, `"payments_ops_q2"`, `"customer@example.com"` | Processor trace ARN, safe-identifier ops owner, and notification recipient. |

#### S02 (`s02_reassignment.json` / `s02_gateway_handover.json`)

| Field | Default | Description & Rules |
| :--- | :--- | :--- |
| `tenant_id`, `execution_id`, `db_path` | `"tenant_ent"`, `"exec_reassignment_01"`, `":memory:"` | Execution scope and optional storage override. |
| `resources` | `["res_srv_01", "res_srv_02"]` | Non-empty list of resource IDs bound by `ALL_SUBJECTS_MATCH`. Both supplied files list 3 resources. |
| `destination_owner`, `accountable_owner`, `issue_ref` | `"dest_owner_q7"`, `"q7_owner"`, `"reassignment_failure_srv"` | Target resource owner, safe-identifier ticket owner, and issue tag. |
| `repair_time`, `dispatch_time`, `resolution_time` | `10`, `15`, `30` | Non-negative integers (`dispatch >= repair`; `resolution >= dispatch` when resolution enabled). |
| `witness_valid_until`, `token_expiry` | `90`, `95` | Positive integers, both strictly `> dispatch_time`. |
| `recipient`, `include_reassignment_resolution` | `"ops_lead@example.com"`, `true` | Recipient email; `false` leaves `REASSIGNMENT_ORIGINAL_OBLIGATION` `OPEN`. |

#### S14 (`s14_compensation.json`)

| Field | Default | Description & Rules |
| :--- | :--- | :--- |
| `tenant_id`, `execution_id`, `db_path` | `"tenant_mkt"`, `"exec_s14_host_02"`, `":memory:"` | Execution scope and optional storage override. |
| `host_id`, `initial_version`, `initial_balance` | `"host_acc_42"`, `7`, `1000` | Safe-identifier host account ID, initial version (`>= 1`), and starting balance. |
| `forward_delta`, `intervening_delta` | `150`, `-50` | Non-zero integer deltas for forward credit and concurrent update triggering `412`. |
| `forward_time` .. `dispatch_time` | `1`, `20`, `30`, `35`, `40` | Non-negative integers: `forward <= intervening <= compensation <= repair <= dispatch`. |
| `assigned_owner`, `recipient`, `witness_valid_until`, `token_expiry` | `"billing_ops_q7"`, `"host_owner@example.com"`, `100`, `100` | Owner, recipient, and deadlines strictly `> dispatch_time`. |

#### S24 (`s24_stale_invalidation.json`)

| Field | Default | Description & Rules |
| :--- | :--- | :--- |
| `tenant_id`, `execution_id`, `db_path` | `"tenant_mkt"`, `"exec_s24_host_02"`, `":memory:"` | Execution scope and optional storage override. |
| `host_id`, `conflict_version`, `conflict_balance` | `"host_acc_42"`, `9`, `1100` | Safe-identifier host account ID, conflicted version (`>= 1`), and balance. |
| `manual_recovery_delta` | `-150` | Non-zero integer recovery delta applied before delayed Gate 2 claim. |
| `qualification_time`, `queue_time`, `recovery_time`, `claim_time` | `35`, `40`, `45`, `50` | Non-negative integers: `qualification <= queue < recovery <= claim`. |
| `assigned_owner`, `witness_valid_until`, `token_expiry` | `"billing_ops_q7"`, `100`, `100` | Safe-identifier work-item owner and deadlines strictly `> queue_time`. |

---

### Customizing Policies, Templates & Manifests

- **`input/policies/default_policy.json`**: Controls per-scenario repair routes (`create_ticket`), allowed work-item statuses (`["OPEN", "ACCEPTED"]`), residual obligation rules (`RETAIN_OPEN` or `RETAIN_CONFLICT_BLOCKED`), and template bindings.
- **`input/templates/approved_templates.json`**: Defines organization-approved notification schemas. Non-completion templates (`"is_completion_template": false`) are automatically checked to forbid completion wording (`completed`, `resolved`, `settled`, `done`, etc.) in `render_format` or `allowed_status`.
- **`input/manifests/provider_manifests.json`**: Declares the 7 provider capability contracts (freshness `max_age_sec`, idempotency retention windows, supported operations, verifiers, and validity modes).
- **Workflow Extensions (`input/workflows/s01_workflow.json`–`s24_workflow.json`)**: You can append extra successor steps directly to the built-in workflow files, and they automatically execute through Gate 1 and Gate 2.

---

### Authoring Custom No-Code Organization Playbooks (`input/workflows/*.json`)

Any team can model and test its own multi-step recovery scenario **without writing any code**:

1. **Copy the starter playbook:** Duplicate `input/workflows/s05_custom_playbook.json` inside `input/workflows/` (for example, `my_vip_refund.json`).
2. **Give it a unique ID:** Set `"mode": "playbook"` and `"workflow_id": "MY_VIP_REFUND"` (and customize `title`, `tenant_id`, `execution_id`, `predecessor`, `successors`, `policy`, and `execution_steps`).
3. **Validate your playbook:** Press `[2]` in the Interactive Console, or run:
   - Windows: `.\rollback-control.exe validate-config`
   - Apple MacBook / Linux: `./rollback-control validate-config`
4. **Execute it end-to-end:**
   - Windows: `.\rollback-control.exe run --workflow MY_VIP_REFUND --mode mock`
   - Apple MacBook / Linux: `./rollback-control run --workflow MY_VIP_REFUND --mode mock`
   - *(Or edit `s05_custom_playbook.json` in place and press `[7]` in the Interactive Console.)*

> **Refund playbooks:** Keep `"obligation_type": "CUSTOMER_CREDIT"` in the `predecessor` block. If it is missing, misspelled or different, the refund stays `OPEN` even when the correct bank credit arrives.

#### Supported Declarative Playbook Actions (9 Actions)

| Action | Key Parameters | What It Executes Through the Controller |
| :--- | :--- | :--- |
| `seed_payment` | `payment_id`, `amount`, `max_allowable_credit`, `currency`, `destination_scope` | Seeds the simulated payment, initializes conserved credit cap, and opens the original obligation. |
| `seed_host_account` | `host_id`, `version`, `balance`, `initial_obligation_state` | Seeds a versioned host account and registers the original-effect obligation. |
| `dispatch_refund` | `occurrence_id`, `payment_id`, `amount`, `currency`, `idempotency_key`, `simulate_timeout`, `deadline` | Issues token $\rightarrow$ Gate 1 $\rightarrow$ Gate 2 $\rightarrow$ `CredentialHoldingGateway` refund dispatch (and optional timeout to `UNKNOWN`). |
| `inject_dispute` | `payment_id`, `dispute_id`, `amount`, `currency` | Submits signed `VERIFIER_DISPUTE_WEBHOOK` evidence (the recorded dispute ID and amount must equal the signed ones), recording overlap exposure and activating `DISPUTE_MUTUAL_EXCLUSION`. |
| `attempt_completion_notice` | `occurrence_id`, `case_id`, `payment_id`, `template_id`, `status`, `recipient`, `deadline` | Negative test verifying Gate 1 blocks premature completion notices while the original obligation is unresolved. |
| `qualify_work_item_repair` | `occurrence_id`, `edge_id`, `successor_occurrence_id`, `issue_ref`, `assigned_owner`, `valid_until`, `deadline` | Creates a gateway-authorized ops ticket, verifies it via `VERIFIER_WORK_ITEM_HANDOFF`, and commits the scoped `EdgeSatisfactionLink`. |
| `dispatch_pending_notice` | `occurrence_id`, `edge_id`, `payment_id`, `dispute_id`, `template_id`, `status`, `recipient`, `deadline` | Authorizes, claims, and delivers a constrained pending-status notice linked to the verified ops ticket. |
| `submit_issuer_posting` | `payment_id`, `amount`, `currency`, `destination_scope`, `finality` (`"FINAL"` or `"PROVISIONAL"`), `credit_route` (default `"REFUND"`) | Submits signed `VERIFIER_ISSUER_POSTING_FINAL` bank settlement evidence (`FINAL` with route `REFUND` resolves `PAYMENT_REFUND_OBLIGATION`; any other route, such as `DISPUTE`, is rejected). |
| `dispatch_completion_notice` | `occurrence_id`, `case_id`, `payment_id`, `template_id`, `status`, `recipient`, `deadline` | Authorizes, claims, and delivers `TPL_COMPLETION_NOTICE_V1` once the original obligation is verified `RESOLVED`. |

---

### Five Quick Hands-On Experiments (Try in 5 Minutes)

1. **Compare `PROVISIONAL` vs. `FINAL` Bank Posting:** Copy `input/configs/s01_with_issuer_posting.json`, change `"issuer_posting_finality"` from `"FINAL"` to `"PROVISIONAL"`, and run `demo --scenario S01 --config <your_copy.json>`. Watch the controller reject provisional posting, keep the credit obligation `OPEN`, and deliver `1` notice instead of `2`.
2. **Shorten the Processor Retention Window:** Copy `input/configs/s01_dispute_overlap.json`, lower `"idempotency_retention_sec"` to `20`, and set `"dispute_time": 25`, `"restart_time": 30`, `"retry_check_time": 35`, `"reconciliation_time": 40` to observe `RETENTION_BOUNDARY_EXCEEDED`.
3. **Test Custom Host Balances in S14:** Copy `input/configs/s14_compensation.json` and set `"initial_balance": 2000`, `"forward_delta": 300`, `"intervening_delta": -75`. Verify `If-Match: 8` fails with `412` and preserves the `-$75` deduction at `$2,225` (`v9`).
4. **Pause Reassignment Before Final Closure (S02):** Set `"include_reassignment_resolution": false` in a copy of `s02_reassignment.json` to see partial-witness rejection, pending handoff delivery, and `REASSIGNMENT_ORIGINAL_OBLIGATION` held safely `OPEN`.
5. **Experience Live Workspace Reload (`S05`):** Double-click the executable to open the Interactive Console, press `[1]` to create a personal workspace, edit `input/workflows/s05_custom_playbook.json` (e.g., change `"amount": 500` to `900`), press `[2]` to validate, `[7]` to run live, and `[9]` to switch to Local SQLite File.

---

## 7. Troubleshooting & FAQ (Windows, Apple MacBook & Linux)

### OS Security Prompts & Integrity Verification (Windows, Apple MacBook & Linux)

> **Security & Integrity Assurance (No Malicious Code / Virus):** `rollback_control` is 100% open-source (MIT License) with zero required third-party dependencies in its core runtime, and every official release package is built directly from the public GitHub repository on GitHub-hosted CI runners. Because release executables are currently **unsigned** (no paid Authenticode or Apple Developer ID certificate yet), Windows and macOS display an "unrecognized / unverified developer" warning by default — this is a standard OS policy for unsigned open-source software, **not** a malware detection. Linux normally shows no such warning, so check the SHA-256 value there too.
>
> **Verify the SHA-256 checksum first:** Before approving any downloaded package, compare its SHA-256 hash against the official [`SHA256SUMS.txt`](https://github.com/rollback-control/rollback-control/releases/latest/download/SHA256SUMS.txt) published on the same GitHub Release:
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

#### 1. Windows Defender SmartScreen ("Windows protected your PC")

- **Quickest approval:** Click **More info** $\rightarrow$ **Run anyway** (needed only once for a newly downloaded archive).
- **Unblock before extracting (prevents repeated prompts):** After verifying the SHA-256 checksum above, remove the internet Mark-of-the-Web tag from the `.zip` **before** extracting:
  - **File Explorer (GUI):** Right-click the downloaded `.zip` $\rightarrow$ **Properties** $\rightarrow$ check **Unblock** $\rightarrow$ **Apply** $\rightarrow$ **OK**, then right-click $\rightarrow$ **Extract All**.
  - **Windows PowerShell:**
    ```powershell
    Unblock-File -Path .\rollback-control_vX.Y.Z-windows-x64-enterprise.zip
    Expand-Archive -Path .\rollback-control_vX.Y.Z-windows-x64-enterprise.zip -DestinationPath .\rollback-control
    .\rollback-control\rollback-control_vX.Y.Z.exe
    ```
- Always keep the extracted `_internal\` folder in the same directory as `rollback-control_vX.Y.Z.exe`.

#### 2. Windows 11 Smart App Control ("Smart App Control blocked an app that may be unsafe")

- Unlike SmartScreen, Windows 11 **Smart App Control** hard-blocks unsigned downloaded executables with **no "Run anyway" button** and no per-app allowlist.
- **Recommended ways to run on a Smart App Control-enforced PC (without turning off Smart App Control):**
  - **Option A — Install the official Python wheel from the same GitHub Release** (runs under your signed Python 3.12+ interpreter and is never blocked by Smart App Control):
    ```powershell
    pip install rollback_control-X.Y.Z-py3-none-any.whl
    # Or with PostgreSQL & MySQL drivers included:
    pip install "rollback_control-X.Y.Z-py3-none-any.whl[db]"
    rollback-control
    ```
  - **Option B — Build the Windows bundle yourself** (for developers; needs Python and the project's source code; locally compiled binaries do not carry an internet Mark-of-the-Web tag):
    ```powershell
    powershell -NoProfile -ExecutionPolicy Bypass -File packaging\build_windows_exe.ps1 -Profile enterprise
    ```
  - *(Important: Turning off Smart App Control in **Windows Security $\rightarrow$ App & browser control $\rightarrow$ Smart App Control settings** is a one-way change on consumer Windows 11 that cannot be re-enabled without resetting Windows; prefer Option A or Option B above.)*

#### 3. Apple macOS Gatekeeper ("cannot be opened because the developer cannot be verified")

- First copy `rollback-control_vX.Y.Z.app` out of the mounted `.dmg` (or extracted `.zip`) into a writable folder such as `~/rollback-control/` so macOS Gatekeeper AppTranslocation does not relocate it.
- **Finder (GUI):** Hold **Control**, click `rollback-control_vX.Y.Z.app` in Finder $\rightarrow$ **Open** $\rightarrow$ **Open** (or open **System Settings $\rightarrow$ Privacy & Security $\rightarrow$ Security $\rightarrow$ Open Anyway**).
- **Terminal (after verifying the SHA-256 checksum above):** Clear the downloaded quarantine attribute on the copied app bundle:
  ```bash
  xattr -dr com.apple.quarantine ~/rollback-control/rollback-control_vX.Y.Z.app
  ```
- **Alternatives:** Install the official Python wheel (`pip install "rollback_control-X.Y.Z-py3-none-any.whl[db]"`) or, if you are a developer with the source code, build it on your Mac via `bash packaging/build_macos_dmg.sh --profile enterprise`.

#### 4. Linux ("Permission denied", "GLIBC not found" or "Exec format error")

Linux has no approval dialog like SmartScreen or Gatekeeper. If the application does not start, check these points in order:

- **Extract the whole archive, in a terminal, into your home folder.** This keeps the execute permission and the `_internal/` folder:
  ```bash
  tar -xzf rollback-control_vX.Y.Z-linux-x86_64-enterprise.tar.gz -C ~
  cd ~/rollback-control_vX.Y.Z
  ./rollback-control_vX.Y.Z
  ```
- **"Permission denied":** restore the execute permission, then start it again. If the message stays, the folder is on a drive that does not allow programs to run (often `/tmp`, a USB stick or a network share); move the whole folder to your home folder.
  ```bash
  chmod +x ./rollback-control_vX.Y.Z
  ```
- **Check that your system is supported:** `uname -m` must show `x86_64`, and `ldd --version` must show `2.34` or higher.
  ```bash
  uname -m
  ldd --version
  ```
- **Alternative for ARM computers, Alpine Linux and older distributions:** with Python 3.12 or newer, install the official Python wheel from the same GitHub Release:
  ```bash
  python3 -m venv ~/rollback-control-env
  ~/rollback-control-env/bin/pip install "rollback_control-X.Y.Z-py3-none-any.whl[db]"
  ~/rollback-control-env/bin/rollback-control
  ```

### Windows-Specific Tips

| Symptom | Cause | How to Fix |
| :--- | :--- | :--- |
| **Windows Defender SmartScreen pops up on `rollback-control.exe`** | Newly downloaded unsigned executable is not yet recognized locally. | Click **More info** $\rightarrow$ **Run anyway** (only needed once after confirming the file came from the official release). |
| **Windows 11 Smart App Control blocks `rollback-control.exe` with no "Run anyway" option** | Smart App Control enforces a strict unsigned-binary policy with no per-app override. | Install the Python wheel from the same GitHub Release (`pip install rollback_control-X.Y.Z-py3-none-any.whl`) instead of running the unsigned `.exe`. |
| **PowerShell says `'rollback-control.exe' is not recognized`** | PowerShell requires a leading `.\` for executables in the current folder. | Run `.\rollback-control.exe` (instead of `rollback-control.exe`). |
| **Workspace was created at `C:\Users\<Name>\rollback_control_workspace\` instead of beside the `.exe`** | The executable was placed inside a read-only folder such as `C:\Program Files\`. | This is an automatic safety fallback so your edits and reports can be saved. Move `rollback-control.exe` to a writable folder (e.g., `D:\rollback-control\`) if you want `input/` and `output/` directly beside it. |
| **Pasting a folder path from Explorer includes quotes (`"D:\My Folder"`)** | Windows Explorer's "Copy as path" wraps paths in double quotes. | No action needed — Interactive Menu `[1]` automatically strips surrounding quotes. |

### Apple MacBook (macOS) Tips

| Symptom | Cause | How to Fix |
| :--- | :--- | :--- |
| **"cannot be opened because the developer cannot be verified"** | macOS Gatekeeper blocks newly downloaded unsigned executables on first launch. | Hold **Control**, click the app in Finder $\rightarrow$ **Open** $\rightarrow$ **Open** (or approve in **System Settings $\rightarrow$ Privacy & Security $\rightarrow$ Open Anyway**). |
| **Terminal says `no such file or directory: ./rollback-control`** | `./rollback-control` is the short name used in this manual; the program is inside the `.app`. | Type the full path shown in [Typing Commands](#typing-commands-use-your-actual-file-name). |
| **Workspace created at `~/rollback_control_workspace` instead of next to the app** | App was launched from a read-only `.dmg` (`/Volumes/...`), `/Applications`, or macOS Gatekeeper AppTranslocation. | This is an intentional safety fallback so your edits are never lost. Move the app to a writable folder (such as `~/rollback-control/`) if you want `input/` and `output/` right beside it. |
| **`[WARN] Workspace secrets file '.env' is readable by group/others`** | Default macOS permissions allow group/other read access on newly created files. | Run `chmod 600 /path/to/workspace/.env` in Terminal. |
| **Dragging a folder with spaces into Terminal inserts `\ `** | macOS Terminal escapes spaces (e.g., `/Users/alice/My\ Workspace`). | No action needed — Interactive Menu `[1]` automatically unescapes POSIX `\ ` spaces. |

### Linux Tips

| Symptom | Cause | How to Fix |
| :--- | :--- | :--- |
| **`Permission denied` when starting the application** | The execute permission was lost, for example after copying through a USB stick or a Windows computer. | Run `chmod +x ./rollback-control_vX.Y.Z`, or extract the archive again with `tar -xzf`. |
| **`Permission denied` even after `chmod +x`** | The folder is on a drive that does not allow programs to run (`noexec`, often `/tmp`, USB sticks or network shares). | Move the whole extracted folder to your home folder and start it there. |
| **``version `GLIBC_2.34' not found``, or the MySQL driver does not load** | Your Linux distribution is older than the package supports. | Use Ubuntu 22.04+, Debian 12+, RHEL / AlmaLinux / Rocky Linux 9+, or install the Python wheel. |
| **`Exec format error`** | The computer has an ARM processor (`uname -m` shows `aarch64`); the package is for `x86_64`. | Install the Python wheel. |
| **`not found` or `No such file or directory`, although the file exists** | Alpine Linux and similar distributions do not include glibc. | Install the Python wheel. |
| **`Failed to load Python shared library`** | The executable was moved without its `_internal/` folder. | Extract the archive again and keep both together. To start it from elsewhere, use its full path. |
| **`rollback-control: command not found`** | Linux does not search the current folder. | Start the command with `./` and use the full file name, e.g. `./rollback-control_vX.Y.Z`. |
| **Nothing happens when you double-click the file** | Most Linux desktops do not open a terminal for command-line programs. | Open a terminal in the folder and run `./rollback-control_vX.Y.Z`. |
| **Workspace created at `~/rollback_control_workspace` instead of beside the application** | The application is in a folder you cannot write to, such as `/opt` or `/usr/local`. | This is an intentional safety fallback. Move the folder to your home folder if you want `input/` and `output/` beside the application. |
| **`[WARN] Workspace secrets file '.env' is readable by group/others`** | New files are readable by other users by default on most distributions. | Run `chmod 600 /path/to/workspace/.env`. |

### Configuration & Database Troubleshooting (All Platforms)

| Error Message / Situation | Cause | How to Fix |
| :--- | :--- | :--- |
| **A refund stays `OPEN` after the bank posted a credit** | The evidence is not `FINAL`, is for another credit such as the dispute, or that credit already closed another refund. | In a playbook, check `"finality": "FINAL"` and `"credit_route": "REFUND"` in the `submit_issuer_posting` step. For API errors, see the table in [section 10.2](#102-financial-accounting-principles). |
| **`OBLIGATION_TYPE_NOT_CUSTOMER_CREDIT`**: the refund's own bank credit is refused | The refund was not registered as a customer credit, so the controller does not accept a bank credit for it. | In a playbook, set `"obligation_type": "CUSTOMER_CREDIT"` in the `predecessor` block and run it again. In your own integration, see [Known Limits](#known-limits). |
| **`REFUND_OBLIGATION_NOT_REGISTERED`**: a playbook refund shows `authorized=False` | The S05 playbook sends a refund only after its customer-credit obligation is registered, and the `predecessor` block's `obligation_type` is missing or not `CUSTOMER_CREDIT`. (`REFUND_OBLIGATION_NOT_OPEN` means that obligation is already resolved.) | Set `"obligation_type": "CUSTOMER_CREDIT"` in the `predecessor` block and run it again. The run itself still reports `status: PASSED`, so do not rely on the status alone. In your own integration, register the refund's obligation before sending it (see [section 10.2](#102-financial-accounting-principles), principle 13). |
| **`UNVERIFIED_OBLIGATION_RESOLUTION_REJECTED`** | Your integration tried to mark a refund, or another item that needs proof, as `RESOLVED` without proof. | For a refund, leave it open and submit the bank's evidence. Sending a different type does not help; it is refused too. For your own custom type, see [section 10.3](#103-safe-shutdown-upgrade--incident-runbook). |
| **`INVALID_JSON_SYNTAX` (line X, column Y)** | Missing comma, trailing comma, unquoted key, or curly smart quotes in an edited JSON file. | Open the reported file at the exact line and column shown and fix the syntax. *(Apple MacBook tip: In TextEdit, switch to **Format $\rightarrow$ Make Plain Text** and disable Smart Quotes so straight `"` quotes are saved.)* |
| **`SECURITY_VIOLATION_SECRET_IN_CONFIG`** | A password, API key, or URI password was typed into `runtime.json` or an `input/*.json` file. | Remove the secret from the JSON file and supply it via `ROLLBACK_CONTROL_DB_PASSWORD_MYSQL` / `ROLLBACK_CONTROL_DB_PASSWORD_POSTGRESQL` (or the shared `ROLLBACK_CONTROL_DB_PASSWORD`), a local `.env` file, or the interactive masked prompt. |
| **`TEMPLATE_SCHEMA_VIOLATION_UNAPPROVED_FIELD` or forbidden completion wording** | A non-completion template included words like `"completed"` / `"resolved"` or an unapproved payload field. | Keep pending templates restricted to pending wording and declared `required_fields` / `optional_fields`. |
| **Missing workspace file after accidental deletion** | One of the starter JSON files under `input/` was deleted. | Run `init --repair` (`.\rollback-control.exe init --repair` on Windows or `./rollback-control init --repair` on macOS and Linux) to restore **only** missing defaults without touching your edited files. |
| **`init` created a new workspace, but bare `demo` still uses the current folder's `runtime.json`** | A local `./runtime.json` in your current working directory takes precedence over the saved active-workspace pointer (`init` prints a `[NOTE]` when this occurs). | Either `cd` into the new workspace folder or pass `--runtime <new_workspace>/runtime.json` before the subcommand. |
| **Database connection refused / timeout (`StorageConnectionError`)** | External PostgreSQL or MySQL database service is not running, host/port is wrong, or a firewall is blocking access. | Verify your PostgreSQL (default port `5432`) or MySQL (default port `3306`) service is running and reachable, verify `host`/`port`/`database`/`username` in Menu `[9]`, and run `doctor` (or Menu `[2]`) to confirm. |
| **SSL / TLS handshake error on cloud database** | Cloud PostgreSQL/MySQL services (AWS RDS, GCP Cloud SQL, Azure, Neon, Supabase) require encrypted TLS connections. | In Menu `[9]` (or `runtime.json`), set `"ssl_mode": "require"` (or `"verify-full"` with `"ssl_ca"` pointing to your provider's CA certificate PEM file). |
| **`[DATABASE NOT FOUND]` / database does not exist or missing tables (`auto_migrate: false`)** | The target database was not created on the server yet, or `auto_migrate` is `false` without pre-created tables. | Select menu `[9]`, keep the same settings and answer `y` when asked `Create database ... now?`, or ask your database administrator to run the SQL command it shows. Keep `"auto_migrate": true` unless your DBA applies the 20-table schema manually. |
| **`[DRIVER MISSING] The MySQL / PostgreSQL driver package(s) are not installed`** | You are running from a minimal Python install (without `[db]`), a custom `-offline` SQLite-only build, or a Linux distribution that is too old (see [Linux Tips](#linux-tips)). | Download the standard standalone `-enterprise` package from GitHub Releases (or, for the Python wheel, run the install command shown on screen), then select menu `[9]` again. Menu `[2]` shows `[PASS] Database Drivers: ...` when ready. |
| **`[LOGIN FAILED] ... wrong username or password`** | The username or password is wrong, or a saved password variable holds an old password. | Check the username in menu `[9]`. If the message names an environment variable (e.g. `ROLLBACK_CONTROL_DB_PASSWORD_MYSQL`), update or remove that variable and restart the application, or choose `[2] Enter a different password` when asked. |
| **A password variable you set is not detected** (on Windows the console shows `[NOTE] ... is saved in your Windows settings, but this program was started before it was set`) | The application, or the terminal / IDE that started it, was already running when you set it; the name is misspelled (macOS and Linux names are case-sensitive); or it was set only in one terminal window. | Set it permanently as described in *How to Supply Database Passwords Safely*, check the exact spelling, then close and restart the application. |
| **`[PERMISSION DENIED]`** | Your database user may not create the database or its tables. | Give your database administrator the SQL command shown on screen, or use a user with the required privileges. |
| **`[SERVER UNREACHABLE]`** | The database server is not running, or the host, port or a firewall blocks the connection. | Start the database service and check the host and port in menu `[9]` (defaults: PostgreSQL `5432`, MySQL `3306`). |
| **`[OVERRIDE ACTIVE]`** | `ROLLBACK_CONTROL_DB_DSN` or `ROLLBACK_CONTROL_DB_BACKEND` is set (as an environment variable or in `.env`) and points to a different database than the one saved in `runtime.json`. | To use the saved database, remove the variable named in the message and restart the application. To keep using the override, no action is needed. |
| **`trace_sink` rejected on in-memory database** | `trace_sink: "db"` was paired with an ephemeral `:memory:` database (`runtime.json` or `--db :memory: --trace-sink db`), which would discard the only trace on exit. | Use `--trace-sink disk` (or `trace_sink: "auto"`) for in-memory runs, or select a persistent database (`sqlite`, `postgresql`, or `mysql`) with `--db` / Menu `[9]`. |
| **`Cannot show/export a stored trace from an ephemeral database`** | `traces show` or `traces export` was invoked against `:memory:` instead of a persistent database. | Pass `--db <path_or_uri>` pointing to the persistent SQLite, PostgreSQL, or MySQL database used for the run, or inspect disk traces directly under `output/`. |

### Known Limits

The controller blocks a "Completed" email until the refund has its own bank proof. It relies on being told correctly what a refund is and which refunds an email covers.

**Bank dispute notices are not received automatically yet**

When a customer disputes a payment, the payment processor sends a notice, for example "the customer has disputed $400". The application cannot receive this notice from a real processor yet. The core engine already supports it:

| Part | Status |
| :--- | :--- |
| Receiving the notice from a real payment processor (webhook, API or file) | **Not available yet** |
| Checking the notice, counting the disputed amount and blocking further refunds on that payment | **Available** in the core engine |
| The notice in scenarios S01 and S05 | **Simulated** by the application |

- **What this means for you:** Without the notice, the controller does not know about the dispute. It still enforces the refund limit of the payment, but after a partial refund it can allow another refund while the bank is also paying the customer back.
- **What your developers can do:** Receive the notice in your own software and check the processor's signature there. Then convert it to evidence signed with a key the controller trusts, and pass it to `record_authenticated_dispute_notification()`. If the call returns `"success": False`, the dispute was not recorded and refunds are not blocked, so raise an alert.
- **Refunds stay blocked after a dispute ends:** There is no action yet that lifts a payment's dispute block. Closing the `DISPUTE_RECONCILIATION` obligation does not lift it.

Once a notice has been passed in, it protects the payment in these situations too. In each example, the customer paid $400:

| Situation | Example | What the controller does |
| :--- | :--- | :--- |
| **The notice arrives before the payment is registered** | A $100 dispute arrives at 10:00, and the payment is registered at 10:05. | Finds the saved dispute and blocks refunds on the payment from the start. |
| **The payment is registered again** | A server restarts and registers all payments again. | Keeps the dispute block, the disputed amount and the earlier refunds. Only the refund limit can change. |
| **One payment has several disputes** | The customer disputes one item for $100 and another for $50. | Counts $150. If the first amount is corrected to $120, it counts $170. |
| **The same notice arrives twice** | Monday's notice is sent again on Thursday, after your team closed the dispute obligation. | Changes nothing; the obligation stays closed. A notice with a different amount reopens it. |
| **Another workflow recorded the dispute** | One workflow waits to retry a $100 refund while another one records the dispute. | Withholds the automatic retry with the reason `DISPUTE_RECONCILIATION_BLOCK`. The refund stays `UNKNOWN`, so check with the processor whether the first request went through. |
| **The dispute is in another currency** | A dispute of €90 on a payment in US dollars. | Blocks refunds, but does not count the amount. Watch the log for `DISPUTE_CURRENCY_MISMATCH`. |

Older releases handled the first five situations incorrectly. If you are upgrading, see [section 10.3](#103-safe-shutdown-upgrade--incident-runbook).

**If you use the menu, the built-in scenarios or playbooks**

- **A refund playbook needs the correct type.** Keep `"obligation_type": "CUSTOMER_CREDIT"` in the `predecessor` block. With a missing or wrong type, the refund is not sent (`REFUND_OBLIGATION_NOT_REGISTERED`) and the "Completed" email stays blocked. Correct the type and run the playbook again.
- **`status: PASSED` means the playbook ran, not that the refund worked.** A run reports `PASSED` and exits with code 0 once every step has run, even when a refund was refused or stays open. Check each step's `authorized` and `outcome` in the console or in `s05_playbook_trace.json`, and the trace's `final_original_obligation_state` (`RESOLVED` only after the bank's exact posting or a signed review).

**If your own software calls the controller, ask your developers to check these points**

- **Register each refund as `CUSTOMER_CREDIT`.** With any other type, its real bank credit is refused. What else happens, and how to recover, depends on the type that was used:
  - **`DEPENDENCY_OBLIGATION` or `DISPUTE_RECONCILIATION`:** The controller cannot know that this is a refund. It can be closed without bank proof, so the customer could get a "Completed" email too early. To recover, register it again with the same obligation ID as `CUSTOMER_CREDIT` and `OPEN`. The corrected type is saved, and a refund that was already closed is reopened. An email that was already sent cannot be recalled.
  - **Any other type, including a misspelled one:** The refund stays open and the "Completed" email stays blocked, but the type cannot be corrected. To recover, register the refund as `CUSTOMER_CREDIT` under a **new** obligation ID, and use the new ID for the bank credit and the "Completed" email.
- **Do not reuse a dispute's obligation ID for a refund.** If a `DISPUTE_RECONCILIATION` obligation is registered again as `CUSTOMER_CREDIT`, its type changes and it can stop blocking new refunds while the dispute is still open. Give each refund its own ID.
- **Name every refund that a "Completed" email covers.** The email waits only for the refunds listed in `blocking_obligation_id`. If it covers refunds A and B but lists only A, it can be sent while B is still open. List both, separated by a comma.
- **Check bank credits confirmed by an older release.** Records without an `obligation_id` in the `resource_scope` column of the `effect_evidence` table do not show which refund the credit closed. Using such a credit again is refused in another execution, but not detected within the same one. Check those refunds against your bank statement.

---

## 8. System Architecture & Formal Control-Plane Contracts (Technical Reference)

`rollback_control` pairs a **Dynamic Organization Workspace & Interactive Console Layer** with a deterministic **Two-Gate Control Plane** decoupled from external brokers, web frameworks, and cloud SDKs.

### End-to-End Architecture

```mermaid
flowchart TD
    subgraph Entry["0. Entrypoints, Dynamic Workspace & Config Validation"]
        MENU["Standalone Executable: Interactive Console [0-9, R, Q] & CLI<br/>(Windows, Apple macOS & Linux)"]
        WS["Dynamic Workspace Engine<br/>4-Tier Discovery, 4-Layer Fail-Closed Validator & 3-Tier Secret Ladder"]
        FILES["Editable Workspace: runtime.json (v1.1) & input/<br/>(configs, policies, templates, manifests, workflows)"]
    end

    subgraph PreGate["1. Pre-Gate: Compilation, Verification & Token Issuance"]
        WC["WorkflowCompiler<br/>3-color DFS DAG cycle check + policy + 7 manifests<br/>-> atomic_persist_compiled_workflow()"]
        EV["EvidenceVerifierRegistry + EvidenceSigner<br/>Cryptographic signature checks, strict manifest freshness, finite predicates,<br/>durable verifier_watermarks & trust_keys revocation"]
        TK["Single-Use Authorization Token Issuance<br/>Thread-safe HMAC-SHA256 digest-bound token<br/>bound to occurrence, params, recipient, 7 revisions & expiry"]
    end

    subgraph ControlPlane["2. Two-Gate Control Plane, Multi-DB Storage & TraceSink (CoordinatorLedger)"]
        G1["Gate 1: Atomic Authorization<br/>ClockAuthority + HMAC + capability manifest + validity mode +<br/>anti-smuggling templates + 7-field revision check + single-use token +<br/>stable PK (tenant, exec, occ) + obligations + credit cap & lot reservation"]
        DB[("Built-In Multi-DB StorageBackend<br/>SQLite (:memory: / file) | PostgreSQL 15+ | MySQL 8.0+ InnoDB<br/>20 Tables (incl. run_traces), 2 Immutability Triggers, 9 Indexes")]
        G2["Gate 2: Guarded Dispatch-Claim<br/>Require UNCLAIMED + ClockAuthority (now before dispatch_deadline)<br/>Recheck 7-field revisions, satisfaction link, obligations, cap & lot<br/>CAS UNCLAIMED to CLAIMED or STALE_BLOCKED (releases reservations)"]
        COLLAB["Control-Plane Collaborators:<br/>CompensationController (If-Match 412)<br/>RetryController (E_min acceptance horizon)<br/>CreditExposureManager (conserved cap & lots)<br/>SafeTelemetrySink (14 metrics + redacted logs)"]
        TS["TraceSink (auto | db | disk | both)<br/>output/run_id/ JSON and/or DB run_traces table"]
    end

    subgraph Boundary["3. Credential-Holding Gateway, AdapterRegistry & Participants"]
        GW["CredentialHoldingGateway<br/>Holds participant credentials outside proposing boundary,<br/>records DISPATCHED_PENDING before send, transmits immutable bytes only,<br/>normalizes 2xx / 4xx / UNKNOWN atomically"]
        REG["AdapterRegistry & TransportPolicy<br/>TLS, bounded timeouts, no implicit retries/redirects on single-attempt APIs"]
        ADAPT["Adapters: PaymentProcessor, HostLedger,<br/>WorkItem, NotificationGateway"]
        VER["Verification-Only Contracts: issuer_posting_authority &<br/>native_fenced_inventory_service"]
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
    GW --> REG --> ADAPT
    ADAPT -. "2xx ACCEPTED / 4xx VERIFIED_NO_EFFECT / Timeout UNKNOWN" .-> DB
    VER -. "Signed Evidence & Temporal Closure" .-> EV
```

### Core Formal Contracts

#### A. Monotonic 7-Field Revision Vector, 8-Field Guard & 4 Orthogonal Outbox States
Every execution instance $(\tau, \xi)$ is fenced by a strictly non-decreasing **7-field revision vector**:

$$\mathbf{R} = \langle r_{\text{auth}}, r_{\text{ev}}, r_{\text{graph}}, \epsilon_{\text{trust}}, r_{\text{ver}}, r_{\text{pol}}, r_{\text{man}} \rangle$$

- **Per-execution revisions (`executions` table):** `auth_revision` ($r_{\text{auth}}$), `evidence_revision` ($r_{\text{ev}}$), `graph_revision` ($r_{\text{graph}}$), plus `owner_epoch` for coordinator fencing.
- **Shared registry revisions (`registry_state` table):** `trust_registry_epoch` ($\epsilon_{\text{trust}}$), `verifier_revision` ($r_{\text{ver}}$), `policy_revision` ($r_{\text{pol}}$), `manifest_revision` ($r_{\text{man}}$).
- Outbox rows store an **8-field `AuthorizationGuard`** combining $\mathbf{R}$ with `exposure_rev` from `credit_exposure_ledger`, alongside **four orthogonal state axes**: `dispatch_state`, `remote_effect_state`, `recovery_state`, and `outcome_state`.

#### B. Workflow Compilation & Manifest-Selected Evidence Verification
- **3-Color DFS DAG Cycle Detection:** `WorkflowCompiler` checks explicit `edges` and implicit `predecessor`/`successors`/`depends_on`/`next` links. Unbounded cycles fail closed (`INVALID_GRAPH_UNBOUNDED_CYCLE`), while diamond DAGs and explicitly bounded loops (`bounded=True` with positive integer `max_iterations`) are allowed.
- **Separated Obligations & Atomic Persistence:** Compilation emits per-successor dependency obligations alongside a separately retained original-effect obligation sharing the canonical `subject_set_digest`, persisted together in one atomic transaction. Obligations lacking a manifest-supported verifier are stored as `CONFLICT_BLOCKED`.
- **Evidence Verification (`EvidenceVerifierRegistry`):** Validates cryptographic signatures via `EvidenceSigner`, checks `trust_keys` for durable revocation (`SIGNING_KEY_REVOKED`), enforces manifest identity/scope bindings and fail-closed freshness (`strict_manifest_freshness=True` by default: `valid_until`, `max_age_sec`, `requires_finality`, `allowed_statuses`, `requires_exact_version`), enforces durable monotonic watermarks (`verifier_watermarks`) and unique transaction-allocated `observation_sequence` values (`effect_evidence`), verifies temporal closure (`native_rejection_tombstone`, `if_match_version_verified`, `participant_deadline_closed`, or `bank_settlement_final`), and evaluates finite predicate expression trees (`AND`/`OR` over `TYPED_EQUALITY`, `ENUMERATED_MEMBERSHIP`, and `ALL_SUBJECTS_MATCH` rejecting empty sets, partial witnesses, and incomplete snapshots).

#### C. Gate 1 & Gate 2 Atomic Invariants
1. **Gate 1 (Atomic Authorization):**
   - Verifies fail-closed `ClockAuthority`, HMAC-SHA256 token signature, canonical digest, exact parameter/edge/obligation/recipient bindings, and `now < token.expiry` (`dispatch_deadline = min(deadline, token.expiry)`).
   - Enforces capability manifest, operation allowlist, validity mode (`PARTICIPANT_GUARDED`, `DISPATCH_GUARDED`, `SNAPSHOT_ONLY`), and binds `participant_condition` (`if_match_version` / `acceptance_deadline`) for `PARTICIPANT_GUARDED`.
   - Validates notification payloads against approved templates and renders immutable `rendered_bytes` + SHA-256 `request_digest`.
   - Inside one atomic write transaction: verifies the 7-field revision vector; consumes composite `(issuer, token_id)` in `consumed_tokens`; enforces stable PK `(tenant_id, execution_id, occurrence_id)` (`NEW_CREATED` vs. `EXISTING_REUSED` vs. `BINDING_CONFLICT`); checks blocking obligations, unexpired satisfaction links (capping `dispatch_deadline` to `link.valid_until`), active `DISPUTE_RECONCILIATION` blocks, credit-exposure reservation, and `FINAL` evidence-lot allocation. **On any Gate 1 refusal, the entire transaction rolls back atomically across SQLite, PostgreSQL, and MySQL** — releasing any provisional credit-exposure or lot reservation and consuming zero tokens.
2. **Gate 2 (Guarded Dispatch-Claim):**
   - Runs inside one atomic write transaction immediately prior to wire send.
   - Requires `dispatch_state == 'UNCLAIMED'` and trustworthy `ClockAuthority` with `now < dispatch_deadline`.
   - Re-verifies the full 7-field revision vector, satisfaction link expiration, continuing obligation state (pending notices fail if the blocking obligation became `RESOLVED`; completion notices fail if a blocking obligation reopened), credit exposure caps/shortfalls, and `FINAL` lot reservation.
   - **Pass:** CAS `UNCLAIMED -> CLAIMED` (`claim_generation++`, records `claimed_at`, `checked_at`, `checked_revisions`).
   - **Fail:** Transitions `UNCLAIMED -> STALE_BLOCKED` and atomically releases any `RESERVED` `lot_allocations` and `refund_pending` credit capacity in the same transaction.

#### D. Constrained Anti-Smuggling Templates (`input/templates/approved_templates.json`)

| Template ID | Completion Template? | Required Fields | Allowed Status Values |
| :--- | :---: | :--- | :--- |
| `TPL_REFUND_INVESTIGATION_PENDING_V1` | No | `payment_id`, `status`, `dispute_id` | `INVESTIGATION_PENDING` |
| `TPL_HOST_ADJUSTMENT_PENDING_V1` | No | `template_id`, `status_code`, `ticket_id`, `assigned_owner` | `RECOVERY_INVESTIGATION_PENDING`, `REASSIGNMENT_PENDING` |
| `TPL_REASSIGNMENT_PENDING_V1` | No | `template_id`, `status_code`, `ticket_id`, `assigned_owner` | `REASSIGNMENT_PENDING` |
| `TPL_COMPLETION_NOTICE_V1` | Yes | `case_id`, `status` | `COMPLETED`, `RESOLVED` |

#### E. Revocation Boundary, Normalized Dispatch Outcomes & Retry Acceptance Horizon
Once `CredentialHoldingGateway` records `DISPATCHED_PENDING` and transmits committed immutable `rendered_bytes`:
- **Normalized Outcomes:**
  - **Accepted (`2xx`):** Transitions `CLAIMED`/`DISPATCHED_PENDING` $\rightarrow$ `DISPATCHED` (`outcome_state = ACCEPTED`, and `remote_effect_state = EFFECT_CONFIRMED` for forward host/work-item operations) and consumes `RESERVED` `lot_allocations` (`RESERVED -> CONSUMED`).
  - **Uncertain (`408`, `429`, `5xx`, `TimeoutError`, `ConnectionError`, or missing/invalid `status_code`):** Records `remote_effect_state = UNKNOWN` and `outcome_state = UNKNOWN` (or `recovery_state = INVERSE_UNKNOWN` during compensation) while keeping `dispatch_state = DISPATCHED_PENDING`. Direct resubmission is refused and no fresh `occurrence_id` is ever created.
  - **Definitive Rejection (other non-`2xx`, e.g., `404`, `412`):** Records `dispatch_state = DISPATCHED`, `remote_effect_state = VERIFIED_NO_EFFECT` (non-compensation), `outcome_state = REJECTED`, and atomically releases reserved `lot_allocations` (`RESERVED -> RELEASED`) and `refund_pending` capacity so follow-up actions are not starved.
- **Automatic Retry Gate (`RetryController`):** Reuses the exact stored action, immutable bytes, and idempotency key only when `ClockAuthority` is trustworthy, revisions and `dispatch_deadline` hold, no `DISPUTE_RECONCILIATION` block is active for the execution or the payment (even if another execution recorded the dispute), and arrival is proven within the conservative participant retention horizon:

$$E_{\min} = t_0 + \frac{L}{1 + \rho}$$

where $t_0$ is initial dispatch time, $L$ is `idempotency_retention_sec`, and $\rho$ is bounded clock drift (`PROVEN_ACCEPTANCE_BOUND`), or under a participant-enforced deadline (`PARTICIPANT_ENFORCED_DEADLINE`). Otherwise automatic retry is `WITHHELD` and reconciliation proceeds via authoritative status query without creating a replacement effect.

---

## 9. Relational Storage Schema, Provider Contracts, Security & Observability

### 9.1 Multi-Database Storage Engine & Authoritative 20-Table Schema

All three supported relational dialects — **SQLite** (In-Memory and Local File), **PostgreSQL 15+**, and **MySQL 8.0+ (InnoDB)** — share **exact 20-table, 2-immutability-trigger, and 9-secondary-index parity**:

- **SQLite (`memory` / `sqlite`):** Uses `BEGIN IMMEDIATE` write transactions with bounded transient `SQLITE_BUSY` retry. Requires no external database service.
- **PostgreSQL 15+ (`postgresql`):** Uses thread-safe connection pooling, concurrent-safe `pg_advisory_xact_lock` migrations, deterministic `SELECT ... FOR UPDATE` row locking, fail-closed transaction rollback on Gate 1 refusal and no-op rejections (matching SQLite parity), and bounded jittered retries on `SQLSTATE 40001` (`serialization_failure`), `40P01` (`deadlock_detected`), and `55P03` (`lock_not_available`).
- **MySQL 8.0+ InnoDB (`mysql`):** Uses thread-safe connection pooling, `GET_LOCK` advisory migrations, `utf8mb4` + `STRICT_TRANS_TABLES`, deterministic `SELECT ... FOR UPDATE` row locking, fail-closed transaction rollback on Gate 1 refusal and no-op rejections (matching SQLite parity), and bounded jittered retries on errno `1213` (deadlock) and `1205` (lock wait timeout).
- **Customer-Credit Resolution:** All engines apply the same credit-identity check in the transaction that closes the refund. SQLite relies on `BEGIN IMMEDIATE`; PostgreSQL and MySQL lock the shared `registry_state` row first, as Gate 1 and Gate 2 do, so two workers cannot use one bank credit at the same time. Credit confirmations therefore run one at a time per database.
- **Bounded Memory Safety:** In-memory caches and event buffers are strictly bounded (`max_cache_entries`, `max_event_log_entries`), while outbox reads query the authoritative storage engine directly so concurrent worker updates are immediately visible.

#### Authoritative 20-Table Schema

| # | Table | Purpose |
| :---: | :--- | :--- |
| 1 | `registry_state` | Shared monotonic registry revisions (`trust_registry_epoch`, `verifier_revision`, `policy_revision`, `manifest_revision`). |
| 2 | `executions` | Per-tenant, per-execution monotonic revisions (`auth_revision`, `evidence_revision`, `graph_revision`, `owner_epoch`). |
| 3 | `obligations` | Typed obligations (`ORIGINAL_EFFECT`, `DEPENDENCY_OBLIGATION`, `DISPUTE_RECONCILIATION`, `HOST_RECOVERY`, `CUSTOMER_CREDIT`). |
| 4 | `compiled_plans` | Durable compiled workflow plans (`compilation_digest`, dependency constraints, serialized predicate trees). |
| 5 | `edge_satisfaction_links` | Scoped repair-qualification links (`ticket_id`, `assigned_owner`, `evidence_ids`, `valid_until`). |
| 6 | `inverse_plans` | Sealed pre-dispatch inverse plans (**protected by `inverse_plans_immutable` DB trigger**). |
| 7 | `effect_evidence` | Append-only signed evidence (`key_id`, `signature`, `closure_data`, `plan_digest_ref`, `UNIQUE(tenant_id, execution_id, observation_sequence)`). |
| 8 | `outbox` | Stable PK `(tenant_id, execution_id, occurrence_id)`, immutable `rendered_bytes`/`request_digest` (**`outbox_immutable_request` DB trigger**), 8-field guard, 4 orthogonal states. |
| 9 | `consumed_tokens` | Single-use authorization tokens with composite PK `(issuer, token_id)`. |
| 10 | `credit_exposure_ledger` | Conserved-capacity accounting (`max_allowable_credit`, `refund_pending`, `processor_refund_confirmed`, `policy_counted_issuer_exposure`, `retained_overlap_exposure`, `shortfall_conflict`). |
| 11 | `processor_refund_confirmations` | Idempotent per-refund receipt tracking keyed by `(tenant_id, processor_refund_id)` preventing double-counting across retries/restarts. |
| 12 | `refund_trace_references` | Card-network trace references (e.g. the ARN) of processor refunds, keyed by `(tenant_id, reference_type, reference_value)` and `UNIQUE(tenant_id, processor_refund_id, reference_type)`, each linked to one refund obligation and stored with the signed processor evidence. |
| 13 | `held_credit_reviews` | Held-credit review queue: one row per refund obligation (`UNIQUE(tenant_id, execution_id, obligation_id)`) whose bank credit was held or refused for its amount, an ambiguous route or an unknown trace reference, or opened by hand when no posting arrives. Keeps the authenticated postings and the signed reviewer decision; `state` is `OPEN`, `APPROVED` (final), `REJECTED` or `CLOSED_BY_POSTING`. |
| 14 | `dispute_exposure_estimates` | Separately typed provisional dispute estimates (never satisfies `FINAL` credit posting predicates). |
| 15 | `evidence_lots` | Consumable credit lots (`PROVISIONAL`, `FINAL`, `REVERSED`) with monotonic `source_sequence`. |
| 16 | `lot_allocations` | Per-occurrence reservations (`RESERVED`, `CONSUMED`, `RELEASED` atomically on `STALE_BLOCKED` or definitive no-effect rejection). |
| 17 | `event_log` | Append-only coordination audit trail. |
| 18 | `verifier_watermarks` | Durable monotonic `observation_sequence` and `owner_epoch` per `(participant_id, subject_key)`. |
| 19 | `trust_keys` | Signing key status (`ACTIVE`, `REVOKED`), revocation timestamp, and reason. |
| 20 | `run_traces` | Durable scenario & playbook execution traces (`run_id`, `tenant_id`, `execution_id`, `scenario_slug`, `status`, redacted `config_snapshot`, `provenance`, `trace_payload`). |

- **Database Immutability Triggers (2):** `outbox_immutable_request` (prevents rewriting committed request bytes/digests/identities) and `inverse_plans_immutable` (prevents rewriting sealed pre-dispatch inverse plans).
- **Secondary Indexes (9):** `idx_edge_links_lookup`, `idx_lot_alloc_lot_state`, `idx_lot_alloc_occ`, `idx_outbox_part_state`, `idx_evidence_exec`, `idx_exposure_resource`, `idx_proc_refund_conf_resource`, `idx_run_traces_exec`, and `idx_run_traces_scenario_time`.

---

### 9.2 Seven Provider Capability Contracts (`input/manifests/provider_manifests.json`)

| Manifest Key | `participant_id` | Default Validity Mode | Supported Operations | Registered Verifiers | Key Capabilities & Limits |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `payment_processor_service` | `processor_pay_v1` | `PARTICIPANT_GUARDED` | `refund`, `query_refund` | `VERIFIER_PROCESSOR_REFUND_STATUS`, `VERIFIER_DISPUTE_WEBHOOK` | 60s idempotency window, acceptance deadline; processor status/ARN $\ne$ final issuer credit |
| `issuer_posting_authority` | `service_issuer_posting_v1` | `PARTICIPANT_GUARDED` | `verify_posting` | `VERIFIER_ISSUER_POSTING_FINAL` | Bank settlement finality (`FINAL` required; rejects `PROVISIONAL`/`REVERSED`) |
| `host_ledger_service` | `service_host_ledger_v2` | `PARTICIPANT_GUARDED` | `conditional_update`, `inverse_update` | `VERIFIER_VERSIONED_RESOURCE`, `VERIFIER_HOST_RECOVERY` | `If-Match` version fencing (`412` on concurrent write; no blind overwrite) |
| `native_fenced_inventory_service` | `service_native_fenced_v1` | `PARTICIPANT_GUARDED` | `reserve`, `commit`, `cancel`, `reassign` | `VERIFIER_NATIVE_FENCE_CLOSURE`, `VERIFIER_RESOURCE_REASSIGNMENT` | Epoch fencing & rejection tombstones; 3600s idempotency retention |
| `work_item_tracking_service` | `service_work_item_v1` | `SNAPSHOT_ONLY` | `create_ticket` | `VERIFIER_WORK_ITEM_HANDOFF` | Receipt-only assignment verification; no temporal closure; never resolves original obligation |
| `notification_gateway` | `service_notification_v1` | `DISPATCH_GUARDED` | `notify`, `send_notification`, `send_completion_notification`, `completion_notice` | `VERIFIER_NOTIFICATION_RECEIPT` | Non-idempotent, no status lookup; forbids `PARTICIPANT_GUARDED`; requires Gate 2 recheck |
| `manual_credit_review` | `credit_review_v1` | `SNAPSHOT_ONLY` | `approve_held_credit`, `reject_held_credit` | `VERIFIER_MANUAL_CREDIT_REVIEW` | One signing key per reviewer; signed decision valid 24 h; closes a held refund only through the held-credit review, never as ordinary evidence |

All participant adapters enforce a strict `TransportPolicy` (`timeout_sec=10.0`, `require_tls=True`, `allow_implicit_retries=False`, `allow_redirects=False`) against each manifest — rejecting implicit retries or redirects on non-idempotent/single-attempt endpoints.

---

### 9.3 Security, Key Revocation & Fail-Closed Clock Authority

- **Cryptographic Evidence Verification & Revocation:** Evidence is cryptographically verified before admission. Revoking a signing key marks `(participant_id, key_id)` as `REVOKED` in `trust_keys` and atomically increments `trust_registry_epoch`, invalidating both future evidence signed by that key and any unclaimed outbox rows bound to the old epoch.
- **Fail-Closed Clock Authority:** Live deployments anchor deadlines in a monotonic clock (`MonotonicClockAuthority`) and fail closed (`CLOCK_AUTHORITY_UNTRUSTWORTHY`) on monotonic regression, wall-clock rollback, or clock drift exceeding configured bounds.
- **Secret Hygiene:** Plaintext credentials are rejected fail-closed in all JSON config files and automatically redacted before logging, terminal output, `config.json`, or `run_traces`.

---

### 9.4 Observability & Standardized Metrics

Structured JSON logs automatically redact sensitive keys (`secret`, `credential`, `password`, `signature`, `authorization`, `api_key`, `private_key`). The control plane emits **14 standardized operational metrics** through a fail-safe telemetry boundary (telemetry exporter errors never abort transactional paths):

- **Gate 1 & Gate 2:** `rollback_control.gate1.decisions`, `rollback_control.gate1.latency_ms`, `rollback_control.gate2.decisions`, `rollback_control.gate2.latency_ms`, `rollback_control.gate2.stale_blocked`
- **Dispatch & Retries:** `rollback_control.dispatch.outcomes`, `rollback_control.retry.decisions`
- **Verification, Exposure & Trust:** `rollback_control.verifier.checks`, `rollback_control.exposure.events`, `rollback_control.trust.key_revocations`
- **Obligation Aging:** `rollback_control.obligations.open_count`, `rollback_control.obligations.max_open_age`, `rollback_control.obligations.open_age`
- **Storage Contention:** `rollback_control.storage.busy_retries`

---

## 10. Enterprise Adoption Roadmap, Financial Rules & Operational Runbook

### 10.1 Six-Phase Adoption Roadmap

| Phase | Goal | Key Activities |
| :---: | :--- | :--- |
| **1. Local Evaluation** | Validate invariants offline (~15 min) | Launch the executable, run `validate-config`, `doctor`, built-in scenarios (`S01`/`S02`/`S14`/`S24`), custom playbook `S05`, and `verify --suite all`. |
| **2. Workflow & Manifest Mapping** | Capture real external API limits | Author capability manifests (`provider_manifests.json`) for retention windows, query authority, `If-Match`, validity modes, and notification templates. |
| **3. Historical Replay** | Zero-risk divergence audit | Replay sanitized historical traces offline to quantify duplicate refunds, lost updates, and ghost notices prevented. |
| **4. Shadow Operation** | Live observation, zero writes | Consume live events passively with external dispatches disabled; review Gate 1 rejections, `STALE_BLOCKED` rates, and withheld retries with finance & ops. |
| **5. Controlled Pilot** | Scoped live rollout (1–5%) | Connect to a PostgreSQL 15+ or MySQL 8.0+ database service (`ssl_mode: "require"`), KMS signing, `MonotonicClockAuthority`, Vault-managed gateway credentials, telemetry monitoring, and ops runbooks for `UNKNOWN` / `CONFLICT_BLOCKED`. |
| **6. Broader Deployment** | Full SLA operation | Expand traffic once reconciliation latency, stale-suppression rates, and obligation-age alerts meet operational targets. |

### 10.2 Financial Accounting Principles
1. **Integer Minor Units:** Store monetary amounts as exact 64-bit integers (e.g., `$400.00` $\rightarrow$ `40000` cents; booleans and floating-point values are strictly rejected). *(Offline mock configs use readable integer amounts such as `400` or `750`.)*
2. **Explicit Scope Isolation:** Every exposure ledger row and evidence lot enforces `(tenant_id, resource_id, currency, destination_scope)`; currencies are never mixed implicitly.
3. **Conserved Capacity, Idempotent Confirmations & Reversal Safety:** `refund_pending + processor_refund_confirmed + policy_counted_issuer_exposure <= max_allowable_credit`. Pending reservations convert to confirmed allocations via idempotent `(tenant_id, processor_refund_id)` receipt tracking in `processor_refund_confirmations` (preventing double-counting on retries/restarts); definitive non-`2xx` rejections atomically release `refund_pending` and reserved `lot_allocations`; and post-hoc capacity reductions or `REVERSED` lots set `shortfall_conflict` and bump revisions to block further claims.
4. **Finality Separation:** Processor `SUCCEEDED` + ARN confirms submission to the payment processor only; resolving `CUSTOMER_CREDIT` requires verified `FINAL` issuer-posting evidence (`VERIFIER_ISSUER_POSTING_FINAL`).
5. **Credit Identity:** A bank dispute credit can have the same amount, currency and account as the refund, so callers of `verify_and_resolve_customer_credit()` must name the credit they expect: `expected_route` (e.g. `"REFUND"`), `expected_credit_effect_id`, or both. `resolve_original_obligation()` refuses `CUSTOMER_CREDIT` obligations, because it does not make this check.
6. **One Bank Credit, One Refund:** Within a tenant, a bank credit (`credit_effect_id`) can resolve only one obligation. Delivering the same credit again for the same obligation is safe: it stays `RESOLVED` and no second evidence row is stored for the same `evidence_id`. The check runs inside the resolving transaction on every storage engine (see [section 9.1](#91-multi-database-storage-engine--authoritative-20-table-schema)).
7. **No Closing Without Proof:** `register_obligation()` refuses to set an obligation that needs proof to `RESOLVED` and returns `UNVERIFIED_OBLIGATION_RESOLUTION_REJECTED`. Only `DEPENDENCY_OBLIGATION` and `DISPUTE_RECONCILIATION` need no proof; every other type does, including an unknown or misspelled one. Both the type in the call and the stored type are checked, the stored type inside the saving transaction on every storage engine. Registering an obligation again can change its type from one that needs no proof to one that does, never back; if it was already `RESOLVED`, it takes the state given in that call, so registering it as `OPEN` reopens it. For refunds registered under the wrong type, see [Known Limits](#known-limits).
8. **Exact Amount Only:** `verify_and_resolve_customer_credit()` needs `expected_amount`, the amount of the refund instruction (never the posting's own amount), and resolves the refund only when the bank posted exactly that amount in minor units. A smaller posting (`reason: POSTING_AMOUNT_SHORT`) or a larger one (`POSTING_AMOUNT_EXCESS`) is refused, the refund stays open and the completion notice stays blocked. Postings are never added up: a $250 and a $150 posting do not close a $400 refund; a reviewer settles such cases (principle 12). Every refused posting is kept in the stored `event_log` as `ISSUER_POSTING_REJECTED` with its reason, so a short or excess credit can be followed up. The S05 playbook reads the instructed payment, amount and currency back from the refund's stored outbox row, so the check also holds after a restart, and it accepts a posting only for a playbook with exactly one `dispatch_refund` step.
9. **No Guessing Between Refunds:** If the caller names only the route, a credit cannot be told apart from another refund of the same payment. While another `CUSTOMER_CREDIT` obligation of the same tenant and payment is open, such a credit is held (`AMBIGUOUS_CREDIT_HELD`) and recorded in the `event_log`. Name the bank's `expected_credit_effect_id` to apply it. The check runs inside the resolving transaction on every storage engine.
10. **Ordered Dispute Corrections:** A repeated dispute notice changes nothing. A notice with another amount is a correction and needs a newer signed `observation_sequence` than the saved notice: a tie is refused as `DISPUTE_CORRECTION_CONFLICT`, an older or already stored notice as `DISPUTE_NOTICE_SUPERSEDED` (the verifier usually refuses it first with `DISPUTE_AUTHENTICATION_FAILED`), and an `evidence_id` that already names other signed content as `EVIDENCE_ID_CONFLICT`. So replaying an earlier notice can neither restore its amount nor reopen a resolved dispute. A notice without its own `evidence_id` is named after its signed content, so the stored proof always matches the amount counted. These checks run inside the dispute transaction on every storage engine, and a refused notice stores nothing.
11. **Matching by Trace Reference (ARN):** When the processor reports the card-network reference of a refund (for a card refund, the acquirer reference number, ARN), `record_processor_refund_reference()` links it to that refund. It accepts only the processor's signed update (`VERIFIER_PROCESSOR_REFUND_STATUS`) naming the refund exactly as Gate 2 handed it over, read from the stored outbox row: the same payment, amount, currency and `idempotency_key`. The reference must be `AVAILABLE` and the processor refund already confirmed. One reference names one refund, and a processor refund keeps its first reference. A bank posting that carries a signed `trace_reference` then closes only the refund it was recorded for, even while another refund of the payment is open. A reference of another refund is refused (`TRACE_REFERENCE_BELONGS_TO_OTHER_REFUND`). An unknown one is held (`TRACE_REFERENCE_UNKNOWN`), because the processor's update may still be on its way. Both are recorded in the `event_log`. References are compared upper-cased and without surrounding spaces. Both checks run inside the write transaction on every storage engine. A posting without a reference keeps the rules above.
12. **Held-Credit Review (Manual Close):** A refund whose bank credit cannot close it automatically goes to a review queue instead of being forgotten. An authenticated `FINAL` refund posting refused only for its amount (`POSTING_AMOUNT_SHORT`, `POSTING_AMOUNT_EXCESS`), an ambiguous route (`AMBIGUOUS_CREDIT_HELD`) or an unknown trace reference (`TRACE_REFERENCE_UNKNOWN`) is added once to its refund's review in `held_credit_reviews`, and the result carries its `review_id`. A forged, provisional or `DISPUTE`-route posting, or one naming another refund's reference, is never queued, because the signature, finality, payment, currency and route are checked before the amount. `open_credit_review()` opens a review for a dispatched refund for which no posting arrived. `decide_held_credit_review()` applies a decision only with signed approvals from reviewers of the `credit_review_v1` manifest (`VERIFIER_MANUAL_CREDIT_REVIEW`). Each reviewer signs with their own registered key, one key counts as one reviewer, and every approval signs the `decision_digest` of the same decision terms. The rules below are **provisional, pending supervisor confirmation**:

    | `reason_code` | When | Reviewers | Also required |
    | :--- | :--- | :--- | :--- |
    | `SPLIT_POSTINGS` | Two or more held postings add up exactly to the instructed amount | 1 | Outside reference |
    | `CREDIT_ASSIGNED` | One exact posting held as ambiguous or unknown | 1 | Outside reference |
    | `SHORT_CREDIT_ACCEPTED` | Less than instructed (e.g. a fee) | 2 different | Outside reference, `difference_handling`: `REFUND_AGAIN` or `WRITE_OFF` |
    | `EXCESS_CREDIT_ACCEPTED` | More than instructed | 2 different | Outside reference, `difference_handling`: `RECORD_FOR_FINANCE` |
    | `NO_ISSUER_POSTING` | No posting will arrive; cites no posting | 2 different | Outside reference (e.g. cardholder statement) |

    An approval stores the cited postings as evidence and resolves the refund with `VERIFIER_MANUAL_CREDIT_REVIEW`, which unblocks the completion notice. The review is then final: no second decision, no later posting closes the refund again, and a later bank reversal needs a new obligation. A rejection keeps the refund open, and a new posting opens the review again. A cited posting that already closed another refund is refused (`ISSUER_CREDIT_ALREADY_APPLIED`). If the exact posting arrives first, the refund closes on it and its review becomes `CLOSED_BY_POSTING`. These checks run inside the deciding transaction on every storage engine. Nothing ever closes a refund automatically after a timeout. A genuine credit that arrives after the refund was closed, by its own posting or a reviewer, is extra money: it is logged as `ISSUER_POSTING_REJECTED` (`REFUND_ALREADY_RESOLVED`, or a short or excess reason) and kept in the review's `follow_up` list (`follow_up_state` `OPEN`), without reopening or changing the closed refund. `acknowledge_credit_follow_up()` records, with one signed reviewer approval (provisional), an outside reference and `difference_handling` `RECORD_FOR_FINANCE` or `RETURN_TO_BANK`, citing every unacknowledged credit; it changes no obligation, evidence or refund total. `doctor` warns while reviews are open or have credits to acknowledge, and `reviews list` / `reviews show` display them. Not enforced yet: that the person who issued a refund cannot approve it (the controller does not record who issued it) and an escalation deadline (for example 5 business days).

13. **A Refund Is Registered Before It Is Sent:** A credit named by route alone is held while it may belong to another refund of the payment, including a refund that was sent to the processor (outbox state `CLAIMED`, `DISPATCHED_PENDING`, `DISPATCHED` or `UNKNOWN`) before its `CUSTOMER_CREDIT` obligation was registered. Otherwise that refund's credit could close the wrong refund. This check runs inside the resolving transaction on every storage engine. It reads all of the tenant's customer-credit obligations in one query, so a refund registered at the same moment is seen either as open or as unregistered, and the credit is held in both cases. In strict mode (`CoordinatorLedger(require_registered_refund_obligation=True)`, used by the S05 playbook), Gate 1 also refuses a processor refund unless its execution already holds an open `CUSTOMER_CREDIT` obligation for the payment: `REFUND_OBLIGATION_NOT_REGISTERED`, or `REFUND_OBLIGATION_NOT_OPEN` when that obligation is already resolved. Nothing is reserved or queued when it refuses. Strict mode is off by default only because the demonstration scenarios send refunds that track no customer credit. Integrations that confirm refunds by bank posting should turn it on.

| `error` returned by `verify_and_resolve_customer_credit()` | Meaning | What to do |
| :--- | :--- | :--- |
| `EXPECTED_CREDIT_IDENTITY_REQUIRED` | The caller did not say which credit it expects, or passed a blank value. | Pass `expected_route="REFUND"`, the bank's `expected_credit_effect_id`, or both. |
| `EXPECTED_AMOUNT_REQUIRED` | The caller did not pass the amount of the refund instruction. | Pass `expected_amount`, taken from the refund instruction, never from the posting. |
| `ISSUER_POSTING_VERIFICATION_FAILED` | The evidence is not valid `FINAL` proof of the expected credit. The result's `reason` says why, e.g. `POSTING_AMOUNT_SHORT`, `POSTING_AMOUNT_EXCESS`, `POSTING_ROUTE_MISMATCH` (a `DISPUTE` credit) or `POSTING_EVIDENCE_REJECTED` (not `FINAL`, or not validly signed). | Keep the refund open and obtain the bank's evidence for the refund itself. For a short or excess posting, follow up the `ISSUER_POSTING_REJECTED` entry in the `event_log`. |
| `AMBIGUOUS_CREDIT_HELD` | Only the route was named, and the credit may belong to another refund of the same payment: one that is still open, or one that was sent to the processor before its obligation was registered. The posting joins this refund's review. | Pass the bank's `expected_credit_effect_id` for this refund, deliver the posting with its signed `trace_reference`, or let a reviewer assign it (principle 12). |
| `TRACE_REFERENCE_UNKNOWN` | The posting's trace reference (e.g. ARN) has not been recorded for any refund yet. | Record the processor's reference with `record_processor_refund_reference()`, then deliver the posting again. |
| `TRACE_REFERENCE_BELONGS_TO_OTHER_REFUND` | The posting's trace reference was recorded for another refund. | Keep this refund open; the credit belongs to the refund its reference names. |
| `ISSUER_CREDIT_ALREADY_APPLIED` | This bank credit already resolved another refund. | Keep this refund open and look for its own bank credit. Do not resubmit the same credit under a new `evidence_id`; it is refused too. |
| `EVIDENCE_ID_CONFLICT` | This `evidence_id` already belongs to different stored evidence. | Use a unique `evidence_id` for each piece of evidence, or omit it and let the controller create one. |
| `REFUND_ALREADY_RESOLVED` | The refund was already closed, by its own posting or by a reviewer; a different credit is not applied to it again. It is logged as `ISSUER_POSTING_REJECTED` and kept in the review's `follow_up` list. | Acknowledge it with `acknowledge_credit_follow_up()`: the bank credited more than once, so record it for finance or return it to the bank. |

A refusal that queued the posting for review also returns `review_id`. `decide_held_credit_review()` refuses with one of: `REVIEW_NOT_FOUND`, `REVIEW_NOT_OPEN`, `REVIEW_ALREADY_APPROVED`, `REFUND_ALREADY_RESOLVED`, `REVIEWER_APPROVAL_REQUIRED`, `REVIEWER_APPROVAL_REJECTED` (an approval that is unsigned, signed by a key that is not a reviewer's, expired, or signed for other terms), `DUPLICATE_REVIEWER`, `SECOND_REVIEWER_REQUIRED`, `REVIEW_REASON_INVALID`, `REVIEW_DECISION_INVALID`, `EXTERNAL_REFERENCE_REQUIRED`, `CITED_POSTING_UNKNOWN`, `CITED_POSTING_DUPLICATE`, `CREDITED_TOTAL_MISMATCH`, `REVIEW_RULE_NOT_MET`, `DIFFERENCE_HANDLING_REQUIRED`, `DIFFERENCE_HANDLING_NOT_ALLOWED` or `ISSUER_CREDIT_ALREADY_APPLIED`. A refused decision changes nothing and is logged as `CREDIT_REVIEW_REFUSED`. `acknowledge_credit_follow_up()` refuses with `FOLLOW_UP_NOT_OPEN`, `FOLLOW_UP_CITATION_MISMATCH`, `DIFFERENCE_HANDLING_REQUIRED`, `EXTERNAL_REFERENCE_REQUIRED`, `REVIEW_DECISION_INVALID`, `REVIEWER_APPROVAL_REJECTED`, `REVIEWER_APPROVAL_REQUIRED` or `DUPLICATE_REVIEWER`.

### 10.3 Safe Shutdown, Upgrade & Incident Runbook
- **Graceful Shutdown:** Stop issuing tokens and accepting new Gate 1 calls $\rightarrow$ allow in-flight `CLAIMED`/`DISPATCHED_PENDING` dispatches to settle or record `UNKNOWN` $\rightarrow$ close database connections cleanly.
- **Never Truncate Coordination State:** Upgrading or rolling back application versions must **never** delete rows from `outbox`, `consumed_tokens`, `inverse_plans`, `effect_evidence`, `credit_exposure_ledger`, `processor_refund_confirmations`, `refund_trace_references`, `held_credit_reviews`, `evidence_lots`, `lot_allocations`, `verifier_watermarks`, `trust_keys`, or `run_traces`.
- **Upgrading Code That Confirms Refunds:** Calls to `verify_and_resolve_customer_credit()` that do not name the expected credit, and calls that reuse a bank credit or an `evidence_id`, used to succeed and are now refused (see [section 10.2](#102-financial-accounting-principles)). No schema change is needed. Evidence stored by earlier versions does not record which obligation it closed, so reuse of such a credit is refused in another execution but not detected within the same one.
- **Upgrading Code That Confirms Refund Amounts:** Older releases accepted a posting of at least the expected amount, and the S05 playbook passed the posting's own amount as the expected one, so a $1 or $401 posting could close a $400 refund. Now `expected_amount` is required and must match exactly; a credit named by route alone is held while another refund of the payment is open; and playbook money amounts must be whole numbers (a value such as `400.5` or `"400"` stops the run instead of being rounded). Check refunds that older releases closed against the bank's postings. No schema change is needed.
- **Adding Trace Reference Matching and the Held-Credit Review Queue:** The schema gains the `refund_trace_references` and `held_credit_reviews` tables (20 tables). With `auto_migrate: true` they are created on the next start; with `auto_migrate: false` a DBA must create them from `storage/schema.py` before upgrading, or recording a reference or holding a posting fails (`doctor` warns when `held_credit_reviews` is missing or out of date). A `held_credit_reviews` table created by a development build before the follow-up columns were added lacks `follow_up`, `follow_up_state` and `follow_up_decisions`, and `auto_migrate` does not add columns to an existing table; add them with `ALTER TABLE ... ADD COLUMN`, using the column definitions in `storage/schema.py`. Postings that close their refund directly behave as before; a refund that resolves directly now refuses any different later credit (`REFUND_ALREADY_RESOLVED`) and keeps it for follow-up. A route-only credit is now also held while another refund of the payment was sent without a registered obligation; if your integration registers obligations after dispatch, register them before dispatch and turn on `require_registered_refund_obligation`. The S05 playbook now runs in this strict mode: a playbook whose `predecessor` type is missing or wrong used to send the refund and leave it open, and now does not send it.
- **Upgrading Code That Records Dispute Corrections:** Older releases accepted a corrected amount with the same signed `observation_sequence`, so replaying the earlier notice restored its amount and could reopen a resolved dispute, and a correction without an `evidence_id` was counted while the stored proof kept the earlier amount. Now a correction needs a newer sequence, and each notice version without an `evidence_id` gets its own id. Check disputes corrected under older releases against the processor's records. No schema change is needed.
- **Upgrading Code That Records Disputes:** `record_authenticated_dispute_notification()` now refuses a `dispute_id` or `dispute_amount` that differs from the signed notice, or is missing from it, with `DISPUTE_AUTHENTICATION_FAILED`. Older releases did not compare them, so check disputes recorded earlier against the processor's records. No schema change is needed.
- **Upgrading Code That Registers Payments Again:** In older releases, calling `initialize_account()` again for a payment reset its refund totals to zero and deleted its refund receipts, so the same money could be refunded twice. Now only the limit can change. Totals that were already reset cannot be restored automatically: before resuming, compare payments that your code registered more than once with the processor's records.
- **Upgrading Code That Registers Payments With Disputes:** In older releases, `initialize_account()` cleared the dispute block of a payment, and a dispute saved before the account existed did not block it. Now the block is kept, so such a payment refuses new refunds. Accounts already stored without their block are corrected when the payment is registered again or a notice for it arrives. No schema change is needed. A custom storage backend must apply the same rules; see the comments above `persist_credit_exposure()` and `atomic_record_dispute_notification()` in `storage/protocol.py`.
- **Upgrading Code That Handles Several Disputes or Retries:** Older releases counted only the latest dispute of a payment, reopened a closed dispute obligation when its notice was repeated, and did not stop an automatic retry for a dispute recorded by another execution. A disputed total that is too low is corrected when the payment is registered again or a notice for it arrives. A refund that an older release already retried cannot be recalled: compare refunds on disputed payments with the processor's records.
- **Repeated Demo Runs:** S01 and playbooks run again on the same database use a new payment number such as `pay_tx_901_run2`, because the earlier run's dispute stays saved.
- **Upgrading Code That Registers Obligations:** In older releases, `register_obligation()` could close a refund without proof if the call named a different type, or if the refund was first registered under a wrong or misspelled type. Such calls are now refused. Before resuming, check any refund that your code closed in either way against the bank's records. Also note:
  - Closing your own custom obligation type directly is now refused with `UNVERIFIED_OBLIGATION_RESOLUTION_REJECTED`. Resolve it with `resolve_original_obligation()` and evidence, or register it as `DEPENDENCY_OBLIGATION` if it needs no proof.
  - Registering an existing `DEPENDENCY_OBLIGATION` or `DISPUTE_RECONCILIATION` again under a type that needs proof now saves the new type. Rows already stored under a wrong type change only when they are registered again. No schema change is needed.
  - A custom storage backend with its own writers must apply the same rule; see the comment above `persist_obligation()` in `storage/protocol.py`.
- **Never Mint New Occurrences for `UNKNOWN` Effects:** Retry only with the exact stored `occurrence_id` and idempotency key inside $E_{\min}$, or reconcile via authoritative status lookup.
- **Audit Open Obligations Before Resuming:** Query `obligations WHERE state IN ('CONFLICT_BLOCKED', 'OPEN', 'ACTIVE')` and verify accountable ops tickets exist before re-enabling automated workers. Use `traces list` and `traces show <run_id>` to inspect stored audit traces.

---

## 11. Automated Verification, Ablation Matrix & Reproducibility

### Evaluator Oracle Isolation
Rigorous verification maintains strict isolation between the **decision controller** and the **physical participant oracle**. The controller has zero read access to hidden simulator state (`payments`, `host_accounts`, `processor_idempotency_cache`, `work_items`, `delivered_notifications`) and decides strictly from durable storage and authenticated inputs. Safety invariants are verified against the oracle only *after* controller decisions complete.

### Running the Built-In Automated Verification Suite

You can run the complete verification suite directly from the standalone executable — either by selecting **`[8]`** in the Interactive Console Menu or from the command line:

- **Windows (PowerShell):**
  ```powershell
  # Run acceptance (5/5 + 3 governance gates) + 5 ablations + 5 baseline comparisons
  .\rollback-control.exe verify --suite all
  ```
- **Apple MacBook & Linux (Terminal):**
  ```bash
  # Run acceptance (5/5 + 3 governance gates) + 5 ablations + 5 baseline comparisons
  ./rollback-control verify --suite all
  ```

### 5-Factor Dynamic Ablation & Baseline Comparison Matrix

| Ablation ID | Control Mechanism Tested | Disabled / Conventional Condition | Fault Injected | `rollback_control` Result | Conventional Failure |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **ABL-01** | Stable Logical Occurrence Key | Ephemeral token-keyed outbox | Worker crashes after dispatch; restarts with fresh token | Reuses occurrence row (`EXISTING_REUSED`); 1 refund ($400) | Duplicate row; 2 refunds ($800 debited) |
| **ABL-02** | Gate 2 Revision & Obligation Guards | Gate 2 recheck bypassed | Manual recovery resolves obligation during queue delay | `STALE_BLOCKED`; 0 ghost notices sent | Bypassed recheck; 1 stale notice sent |
| **ABL-03** | Deduplication Acceptance-Interval Contract | Blind retry past retention window | 5s latency pushes arrival to $t=63\text{s}$ (cache expired at $t=61\text{s}$) | Retry withheld; 1 refund ($400) | Blind retry executed; duplicate debit ($800) |
| **ABL-04** | Conserved-Capacity Credit Exposure Ledger | Scalar receipt matching without dispute block | Bank dispute arrives while platform refund is `UNKNOWN` | Gate 1 blocks retry; $800 overlap retained | Platform retry runs; $1,200 credited on $400 charge (300%) |
| **ABL-05** | Conditional Write (`If-Match`) & Inverse Plan | Blind snapshot balance restore | Intervening -$50 cleaning fee (`v8 -> v9`) | `412` preserves fee; $950 after manual recovery | Blind restore overwrites to $1,000 ($50 lost update) |

*(Deterministic comparison summary in `output/baseline_comparison.json`: **5/5 controller invariants preserved** — `0` duplicate remote effects, `0` stale dispatches, `0` lost updates — and **4/5 baseline cases with observed defects**. In the token-refresh case, both arms reuse the same stable provider idempotency key within the deduplication window and each records `$400` refunded; the other four cases exercise delayed stale dispatch, blind compensation, expired deduplication retention, and dispute-overlap retry. Both `benchmark` and `verify --suite benchmarks|all` return a non-zero exit code if any controller invariant fails.)*

---

## Security & License

- **Security & Secret Hygiene:** Never enter plaintext passwords, API keys, or customer payment details into `runtime.json` or any `input/*.json` file, and never share workspace `.env` files. Report any suspected security issue privately per [SECURITY.md](../SECURITY.md) (or to your distribution administrator).
- **License & Attribution:** Distributed under the **MIT License** — see [LICENSE](../LICENSE) and [NOTICE](../NOTICE). Core `rollback_control` has zero third-party runtime dependencies; optional external database drivers (`psycopg`, `pymysql`, `cryptography`, `dbutils`) used by `postgres`/`mysql`/`db` extras carry their own upstream licenses as documented in [NOTICE](../NOTICE). The `-enterprise` packages, which bundle those drivers, also include **`THIRD_PARTY_LICENSES.txt`** with the full license texts of everything bundled (drivers, native libraries and Python) and where to obtain their source code. Always keep `LICENSE`, `NOTICE` and (for the database edition) `THIRD_PARTY_LICENSES.txt` alongside redistributed standalone packages.
