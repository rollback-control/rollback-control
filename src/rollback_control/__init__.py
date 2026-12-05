"""
rollback_control - Distributed Recovery Controller with Two-Gate Authorization.

Main exports:
- CoordinatorLedger: Two-gate authorization recovery coordinator.
- SQLiteStorageEngine: Durable SQLite transactional persistence.
- SimulatorGroundTruth: Hidden evaluator oracle and fault simulation.
- BaseAdapter, API_MANIFESTS: Provider adapter contracts and capability manifests.
"""

import logging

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

__version__ = "0.1.0a1"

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
