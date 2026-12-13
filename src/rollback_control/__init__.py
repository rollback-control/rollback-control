"""
rollback_control - Distributed Recovery Controller with Two-Gate Authorization.

Main exports:
- CoordinatorLedger: Two-gate authorization recovery coordinator.
- SQLiteStorageEngine: Durable SQLite transactional persistence.
- SimulatorGroundTruth: Hidden evaluator oracle and fault simulation.
- BaseAdapter, API_MANIFESTS: Provider adapter contracts and capability manifests.
"""

import importlib.metadata
import logging
import tomllib
from pathlib import Path

from rollback_control.adapters.manifests import API_MANIFESTS
from rollback_control.benchmarks.comparison import run_executed_comparison
from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.core.models import (
    AuthorizationGuard,
    CreditExposureRecord,
    DispatchState,
    EdgeSatisfactionLink,
    ExecutionRecord,
    ObligationRecord,
    ObligationState,
    OutboxRecord,
    ValidityMode,
)
from rollback_control.core.observability import InMemoryTelemetrySink, NoOpTelemetrySink, TelemetrySink
from rollback_control.scenarios.s14_compensation import run_s14_demo
from rollback_control.scenarios.s24_stale_invalidation import run_s24_demo
from rollback_control.storage.sqlite_engine import SQLiteStorageEngine
from rollback_control.verification.acceptance import run_acceptance_suite

logging.getLogger("rollback_control").addHandler(logging.NullHandler())

def _resolve_runtime_version() -> str:
    """Resolve installed package version from distribution metadata or source pyproject.toml."""
    try:
        return importlib.metadata.version("rollback_control")
    except importlib.metadata.PackageNotFoundError:
        pass
    pyproject_path = Path(__file__).resolve().parents[2] / "pyproject.toml"
    if pyproject_path.is_file():
        try:
            data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
            project = data.get("project", {})
            if isinstance(project, dict) and isinstance(project.get("version"), str):
                return project["version"].strip()
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return "0.1.0a1"


__version__ = _resolve_runtime_version()

__all__ = [
    "API_MANIFESTS",
    "AuthorizationGuard",
    "CoordinatorLedger",
    "CreditExposureRecord",
    "DispatchState",
    "EdgeSatisfactionLink",
    "ExecutionRecord",
    "InMemoryTelemetrySink",
    "NoOpTelemetrySink",
    "ObligationRecord",
    "ObligationState",
    "OutboxRecord",
    "SQLiteStorageEngine",
    "TelemetrySink",
    "ValidityMode",
    "__version__",
    "run_acceptance_suite",
    "run_executed_comparison",
    "run_s14_demo",
    "run_s24_demo"
]
