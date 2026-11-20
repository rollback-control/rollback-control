# Security Policy and Vulnerability Reporting

## Supported Versions

The following versions of `rollback_control` currently receive security updates and bug fixes:

| Version | Supported | Minimum Python |
| :--- | :--- | :--- |
| `0.1.0a1` (Research Alpha) | Yes | Python 3.12 |
| `< 0.1.0` | No | EOL |

---

## Reporting a Vulnerability

If you discover a security vulnerability or sensitive correctness defect affecting financial transactions, credit exposure ledgers, or authorization gates, please report it through private channels.

**Do NOT report security vulnerabilities via public GitHub issues, discussions, or pull requests.**

### Private Reporting Channel
- Please submit reports via GitHub Private Vulnerability Reporting on the repository.
- Alternatively, email the designated security contact:
  - **Security Contact:** Nilotpal De (Lead Architect) & Dr. Biplab Pal
  - **Email:** `security@rollback-control.org` (cc: `nilotpal.de@antigravity-systems.internal`)

### What to Include
When reporting a security issue, please provide:
1. A clear description of the potential vulnerability or race condition.
2. Steps to reproduce the issue, including environment details (Python version, operating system, database dialect).
3. A minimal reproducible trace or script demonstrating unexpected external side-effects (e.g. duplicate financial dispatch, bypassed Gate 1/Gate 2 rechecks).
4. **CRITICAL:** Redact all real-world credentials, Stripe secret keys, database connection strings, customer identifiers, or proprietary agreement excerpts from your submission.

### Response Time & SLA
We acknowledge receipt of security vulnerability reports within **two business days** and provide a preliminary risk assessment and remediation timeline within **five business days**.
