"""
Declared Provider Capability Manifests.
Every adapter explicitly specifies its operation version, evidence authority,
identity and scope binding, freshness condition, temporal-closure capability,
retention horizons, and supported verifications (Claim 1(a)-(b), 5, 9, 11, 13, 14).

Loaded dynamically from canonical JSON (`rollback_control.defaults/manifests/provider_manifests.json`)
so organization workspaces can override or extend manifests without modifying Python source code.
"""

from typing import Any

from rollback_control.defaults import load_bundled_json

API_MANIFESTS: dict[str, dict[str, Any]] = load_bundled_json("manifests", "provider_manifests.json")

PARTICIPANT_MANIFEST_INDEX: dict[str, dict[str, Any]] = {
    m["participant_id"]: m for m in API_MANIFESTS.values()
}
