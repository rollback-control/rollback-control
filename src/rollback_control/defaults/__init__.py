"""
Canonical default JSON configurations, policies, notification templates,
provider capability manifests, and workflow definitions for rollback_control.

Used directly in Development / Library mode via `importlib.resources`, and
copied into `<workspace>/input/` when initializing an external user workspace
via `rollback-control init` or first-run standalone executable bootstrap.
"""

from __future__ import annotations

import importlib.resources
import json
from typing import Any

# Relative POSIX paths inside `rollback_control.defaults` exported into `<input_dir>/`
DEFAULT_INPUT_FILES: tuple[tuple[str, str], ...] = (
    ("configs", "s01_dispute_overlap.json"),
    ("configs", "s01_with_issuer_posting.json"),
    ("configs", "s02_reassignment.json"),
    ("configs", "s02_gateway_handover.json"),
    ("configs", "s14_compensation.json"),
    ("configs", "s24_stale_invalidation.json"),
    ("policies", "default_policy.json"),
    ("templates", "approved_templates.json"),
    ("manifests", "provider_manifests.json"),
    ("workflows", "s01_workflow.json"),
    ("workflows", "s02_workflow.json"),
    ("workflows", "s14_workflow.json"),
    ("workflows", "s24_workflow.json"),
    ("workflows", "s05_custom_playbook.json"),
)


def read_bundled_text(*parts: str) -> str:
    """Reads a UTF-8 text resource bundled inside `rollback_control.defaults`."""
    node = importlib.resources.files("rollback_control.defaults")
    for part in parts:
        node = node.joinpath(part)
    return node.read_text(encoding="utf-8-sig")


def load_bundled_json(*parts: str, strip_meta: bool = True) -> dict[str, Any]:
    """Loads and parses a JSON object from `rollback_control.defaults`."""
    raw_text = read_bundled_text(*parts)
    parsed = json.loads(raw_text)
    if not isinstance(parsed, dict):
        joined = "/".join(parts)
        raise ValueError(f"Bundled resource '{joined}' must contain a top-level JSON object")
    if strip_meta:
        return {k: v for k, v in parsed.items() if not k.startswith("_")}
    return parsed
