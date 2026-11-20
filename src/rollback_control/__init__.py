"""
rollback_control - Distributed Recovery Controller with Two-Gate Authorization.

Main exports:
- CoordinatorLedger: Two-gate authorization recovery coordinator.
- SQLiteStorageEngine: Durable SQLite transactional persistence.
- SimulatorGroundTruth: Hidden evaluator oracle and fault simulation.
- BaseAdapter, API_MANIFESTS: Provider adapter contracts and capability manifests.
"""

from rollback_control.core.models import (
    ObligationState, DispatchState, ValidityMode,
    AuthorizationGuard, ExecutionRecord, ObligationRecord,
    EdgeSatisfactionLink, OutboxRecord, CreditExposureRecord
)
from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.storage.sqlite_engine import SQLiteStorageEngine
from rollback_control.adapters.manifests import API_MANIFESTS
from rollback_control.scenarios.s14_compensation import run_s14_demo
from rollback_control.scenarios.s24_stale_invalidation import run_s24_demo
from rollback_control.verification.acceptance import run_acceptance_suite
from rollback_control.benchmarks.comparison import run_executed_comparison

__version__ = "0.1.0a1"

__all__ = [
    "__version__",
    "CoordinatorLedger",
    "SQLiteStorageEngine",
    "API_MANIFESTS",
    "ObligationState",
    "DispatchState",
    "ValidityMode",
    "AuthorizationGuard",
    "ExecutionRecord",
    "ObligationRecord",
    "EdgeSatisfactionLink",
    "OutboxRecord",
    "CreditExposureRecord",
    "run_s14_demo",
    "run_s24_demo",
    "run_acceptance_suite",
    "run_executed_comparison"
]
