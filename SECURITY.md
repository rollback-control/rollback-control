# Security Policy and Vulnerability Reporting

## Supported Versions

The following versions of `rollback_control` currently receive security updates and bug fixes:

| Version | Supported | Minimum Python |
| :--- | :--- | :--- |
| `1.x` (latest release) | Yes | Python 3.12+ |
| `< 1.0.0` (pre-release builds, including `0.1.0a1`) | No | EOL |

---

## Reporting a Vulnerability

If you discover a security vulnerability or sensitive correctness defect affecting financial transactions, credit exposure ledgers, or authorization gates, please report it through private channels.

**Do NOT report security vulnerabilities via public GitHub issues, discussions, or pull requests.**

### Private Reporting Channel
- Please submit reports via GitHub Private Vulnerability Reporting on the repository.
- Alternatively, email the designated security contact:
  - **Security Contact:** Amit Datta (datta.amit.2019@gmail.com), Nilotpal De (nilotpalde@gmail.com) and Rishu Ghose (rishu287@gmail.com)

### What to Include
When reporting a security issue, please provide:
1. A clear description of the potential vulnerability or race condition.
2. Steps to reproduce the issue, including environment details (Python version, operating system, database dialect).
3. A minimal reproducible trace or script demonstrating unexpected external side-effects (e.g. duplicate financial dispatch, bypassed Gate 1/Gate 2 rechecks).
4. **CRITICAL:** Redact all real-world credentials, payment processor secret keys, database connection strings, customer identifiers, or proprietary agreement excerpts from your submission.

### Response Time & SLA
We acknowledge receipt of security vulnerability reports within **two business days** and provide a preliminary risk assessment and remediation timeline within **five business days**.
