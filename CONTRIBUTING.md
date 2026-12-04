# Contributing to `rollback_control`

Thank you for your interest in contributing to `rollback_control`! We welcome contributions that improve correctness, documentation, provider adapter coverage, and benchmark verification.

---

## 1. Contributor License Agreement & Rights Authority

All contributions to `rollback_control` are distributed under the **Apache License, Version 2.0**.
By submitting a pull request, you represent and warrant that:
1. You are the sole author of the contribution or are authorized by your employer or institution to submit the contribution under Apache 2.0.
2. The submission does not incorporate confidential, proprietary, or patented materials without explicit licensing authority.
3. Every commit includes a Developer Certificate of Origin (DCO) sign-off (`git commit -s`).

---

## 2. Development Setup

```bash
# Clone the repository
git clone https://github.com/rollback-control/rollback-control.git
cd rollback_control

# Create isolated environment
python3 -m venv .venv
source .venv/bin/activate

# Install in editable mode
pip install -e .

# Run diagnostics
python -m rollback_control doctor

# Run unit tests
python tests/run_tests.py
```

---

## 3. Code Standards & Pull Request Guidelines

1. **Maintain Invariant Integrity:** Any change to Gate 1 authorization, Gate 2 dispatch claim, or credit exposure calculation must include executable negative tests demonstrating invariant preservation.
2. **Deterministic Simulation:** Tests and benchmarks must remain deterministic using fixed seeds and standard libraries.
3. **No External Secrets:** Never commit real API keys, credentials, or production tokens.
4. **Documentation Sync:** Updates to public APIs or schemas must be accompanied by corresponding updates in `docs/` and walkthrough traces.
