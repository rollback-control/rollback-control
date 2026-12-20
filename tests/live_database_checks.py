"""
Refund credit checks against real PostgreSQL and MySQL servers. Run by hand only:

    python tests/live_database_checks.py postgresql
    python tests/live_database_checks.py mysql

The file name does not match `test_*.py`, so pytest, `run_tests.py` and CI never collect it.

It repeats the `*_on_any_engine` tests, which normally use emulated PostgreSQL / MySQL connections, and adds
what an emulation cannot show: two workers racing for one bank credit, closing a refund while its type is being
corrected, or creating a payment while its disputes arrive.

Connections come from `runtime.local.json` and passwords from the usual environment variables. Every test creates
its own `rollback_control_live_<random>` database and drops it; the configured database is never opened. Only
servers on this computer are accepted.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import os
import sys
import threading
import time
import unittest
import uuid
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any, ClassVar
from unittest import mock
from urllib.parse import urlsplit, urlunsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import test_multi_db_storage_and_traces as emulated  # noqa: E402
from isolation import isolated_environment  # noqa: E402
from rollback_control.runtime_config import db_password_variable_names  # noqa: E402
from rollback_control.storage import (  # noqa: E402
    StorageBackend,
    StorageConfig,
    create_storage_engine,
    relational_base,
)
from rollback_control.storage.provisioning import create_database_if_missing  # noqa: E402

BACKENDS = ("postgresql", "mysql")
RACE_ROUNDS = 5
_CONNECTION_FIELDS = ("backend", "host", "port", "username", "password_env", "ssl_mode", "ssl_ca")


def load_connection(backend: str) -> StorageConfig:
    """The developer's connection for `backend`, without its database name."""
    settings = json.loads((REPO_ROOT / "runtime.local.json").read_text(encoding="utf-8"))
    for entry in (settings.get("storage") or {}, *(settings.get("saved_connections") or [])):
        if entry.get("backend") == backend:
            break
    else:
        raise LookupError(f"runtime.local.json has no {backend} connection; add one with menu [9]")
    cfg = StorageConfig(**{key: entry[key] for key in _CONNECTION_FIELDS if entry.get(key) is not None})
    if cfg.host not in ("localhost", "127.0.0.1", "::1"):
        raise LookupError(f"{backend} host {cfg.host!r} is not this computer")
    names = db_password_variable_names(cfg)
    password = next((os.environ[name] for name in names if os.environ.get(name)), None)
    if password is None:
        raise LookupError(f"no {backend} password; set {names[0]}")
    return replace(cfg, password=password)


def drop_database(cfg: StorageConfig) -> None:
    """Drops a database created by `throwaway_database()`; its generated name needs no escaping."""
    if cfg.backend == "postgresql":
        from rollback_control.storage.postgres_engine import _build_postgres_conninfo

        server = urlsplit(_build_postgres_conninfo(cfg)[0])._replace(path="/postgres")
        conn = importlib.import_module("psycopg").connect(urlunsplit(server), autocommit=True)
        statement = f'DROP DATABASE "{cfg.database}" WITH (FORCE)'
    else:
        from rollback_control.storage.mysql_engine import _parse_mysql_params

        kwargs = _parse_mysql_params(cfg)[0]
        kwargs.pop("database", None)
        conn = importlib.import_module("pymysql").connect(**kwargs)
        statement = f"DROP DATABASE `{cfg.database}`"
    with contextlib.closing(conn), contextlib.closing(conn.cursor()) as cur:
        cur.execute(statement)


@contextlib.contextmanager
def throwaway_database(connection: StorageConfig) -> Iterator[StorageConfig]:
    cfg = replace(connection, database=f"rollback_control_live_{uuid.uuid4().hex}")
    if not create_database_if_missing(cfg):
        raise RuntimeError(f"{cfg.database} already exists")
    try:
        yield cfg
    finally:
        drop_database(cfg)


class LiveDatabaseChecks(emulated.TestMultiDatabaseStorageAndTraces):
    """Reuses the emulated tests through `_credit_engines()`; `main()` selects which of them to run."""

    connections: ClassVar[list[StorageConfig]] = []

    @contextlib.contextmanager
    def _credit_engines(self) -> Iterator[list[tuple[str, StorageBackend]]]:
        with contextlib.ExitStack() as stack:
            engines: list[tuple[str, StorageBackend]] = []
            for connection in self.connections:
                cfg = stack.enter_context(throwaway_database(connection))
                engines.append((cfg.backend, stack.enter_context(create_storage_engine(cfg))))
            yield engines

    def _race(
        self, cfg: StorageConfig, rule: str, jobs: list[Callable[[emulated.CoordinatorLedger], dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        """Runs every job at the same moment, each on its own connection. `rule` is the storage check they race past."""
        barrier = threading.Barrier(len(jobs))
        original_rule = getattr(relational_base, rule)

        def _slow_rule(*args: Any) -> Any:
            # Holds the gap between reading the stored rows and saving the new one open, so that without a lock
            # both workers are sure to read before either of them writes.
            decision = original_rule(*args)
            time.sleep(0.3)
            return decision

        results: list[dict[str, Any]] = []

        def _worker(job: Callable[[emulated.CoordinatorLedger], dict[str, Any]]) -> None:
            try:
                with create_storage_engine(replace(cfg, auto_migrate=False)) as engine:
                    coord = emulated.CoordinatorLedger(storage_engine=engine)
                    coord.sim_time = 10
                    barrier.wait(timeout=30)
                    results.append(job(coord))
            except Exception as exc:  # noqa: BLE001 - reported by the assertions of the calling test
                barrier.abort()
                results.append({"success": False, "error": repr(exc)})

        threads = [threading.Thread(target=_worker, args=(job,)) for job in jobs]
        with mock.patch.object(relational_base, rule, _slow_rule):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        return results

    def _assert_one_winner_per_race(self, payments: tuple[str, str]) -> None:
        for connection in self.connections:
            with (
                self.subTest(engine=connection.backend),
                throwaway_database(connection) as cfg,
                create_storage_engine(cfg) as engine,
            ):
                for number in range(RACE_ROUNDS):
                    claims = [(f"{payment}_{number}", f"e{i}_{number}") for i, payment in enumerate(payments)]
                    for payment, exec_id in claims:
                        self._credit_ledger(engine, "t", payment, (exec_id,))
                    results = self._race(cfg, "issuer_credit_conflict", [
                        lambda coord, payment=payment, exec_id=exec_id, credit=f"credit_{number}":
                            self._post_credit(coord, "t", payment, exec_id, credit)
                        for payment, exec_id in claims
                    ])
                    self.assertEqual(
                        sorted(str(r.get("error")) for r in results), ["ISSUER_CREDIT_ALREADY_APPLIED", "None"]
                    )
                    obligations = [engine.get_obligation("t", exec_id, "REFUND_OB") for _, exec_id in claims]
                    self.assertEqual(sorted(str(ob and ob["state"]) for ob in obligations), ["OPEN", "RESOLVED"])

    def test_live_race_for_two_refunds_of_one_payment(self) -> None:
        self._assert_one_winner_per_race(("pay", "pay"))

    def test_live_race_for_refunds_of_two_payments(self) -> None:
        """The two refunds share no payment or execution row, so only the registry lock keeps them apart."""
        self._assert_one_winner_per_race(("pay_a", "pay_b"))

    def test_live_race_between_creating_a_payment_and_its_disputes(self) -> None:
        """Whichever worker is first, the payment ends up blocked and both disputes are counted."""
        for connection in self.connections:
            with (
                self.subTest(engine=connection.backend),
                throwaway_database(connection) as cfg,
                create_storage_engine(cfg) as engine,
            ):
                def _create_payment(coord: emulated.CoordinatorLedger, payment: str) -> dict[str, Any]:
                    coord.exposure_manager.initialize_account(payment, 400, "USD", tenant_id="t")
                    return {"success": True}

                for number in range(RACE_ROUNDS):
                    payment = f"pay_{number}"
                    results = self._race(cfg, "saved_dispute_exposure", [
                        lambda coord, payment=payment: _create_payment(coord, payment),
                        *(
                            lambda coord, payment=payment, dispute=dispute, amount=amount: self._notify_dispute(
                                coord, f"{dispute}_{payment}", amount, exec_id=f"{dispute}_{payment}", payment=payment
                            )
                            for dispute, amount in (("d1", 100), ("d2", 50))
                        ),
                    ])
                    self.assertEqual([r["success"] for r in results], [True] * 3, results)
                    self._assert_dispute_exposure(engine, 150, payment)

    def test_live_race_between_workers_that_register_and_refund_one_payment(self) -> None:
        """Every worker registers the payment first; together they may still refund it only once."""
        for connection in self.connections:
            with (
                self.subTest(engine=connection.backend),
                throwaway_database(connection) as cfg,
                create_storage_engine(cfg) as engine,
            ):
                def _register_and_refund(coord: emulated.CoordinatorLedger, payment: str) -> dict[str, Any]:
                    coord.exposure_manager.initialize_account(payment, 400, "USD", tenant_id="t")
                    return {"success": coord.exposure_manager.allocate_pending_refund(payment, 400, tenant_id="t")}

                for number in range(RACE_ROUNDS):
                    payment = f"pay_{number}"
                    results = self._race(
                        cfg, "saved_dispute_exposure",
                        [lambda coord, payment=payment: _register_and_refund(coord, payment)] * 3,
                    )
                    self.assertEqual(sorted(r["success"] for r in results), [False, False, True], results)
                    exposure = engine.get_credit_exposure(payment, tenant_id="t")
                    assert exposure is not None
                    self.assertEqual(exposure["refund_pending"], 400)

    def test_live_race_between_correcting_a_refund_type_and_closing_it(self) -> None:
        """Whichever worker is first, the refund ends up corrected and open."""
        for connection in self.connections:
            with (
                self.subTest(engine=connection.backend),
                throwaway_database(connection) as cfg,
                create_storage_engine(cfg) as engine,
            ):
                coord = emulated.CoordinatorLedger(storage_engine=engine)
                for number in range(RACE_ROUNDS):
                    exec_id = f"e_{number}"
                    coord.register_obligation("t", exec_id, "REFUND_OB", {"type": "DEPENDENCY_OBLIGATION", "state": "OPEN"})
                    results = self._race(cfg, "merged_obligation", [
                        lambda worker, exec_id=exec_id, data=data:
                            worker.register_obligation("t", exec_id, "REFUND_OB", data)
                        for data in (
                            {"type": "CUSTOMER_CREDIT", "state": "OPEN"},
                            {"type": "DEPENDENCY_OBLIGATION", "state": "RESOLVED"},
                        )
                    ])
                    self.assertLessEqual(
                        {str(r.get("error")) for r in results}, {"None", "UNVERIFIED_OBLIGATION_RESOLUTION_REJECTED"}
                    )
                    obligation = engine.get_obligation("t", exec_id, "REFUND_OB")
                    assert obligation is not None
                    self.assertEqual((obligation["obligation_type"], obligation["state"]), ("CUSTOMER_CREDIT", "OPEN"))


def main(argv: list[str]) -> int:
    if not argv or set(argv) - set(BACKENDS):
        print(f"Name the databases to check: {' '.join(BACKENDS)}", file=sys.stderr)
        return 2
    try:
        LiveDatabaseChecks.connections = [load_connection(backend) for backend in argv]
    except (LookupError, OSError) as exc:
        print(f"Cannot run the live database checks: {exc}", file=sys.stderr)
        return 2
    names = [
        name for name in unittest.defaultTestLoader.getTestCaseNames(LiveDatabaseChecks)
        if name.startswith("test_live_") or name.endswith("_on_any_engine")
    ]
    with isolated_environment():
        result = unittest.TextTestRunner(verbosity=2, failfast=True).run(unittest.TestSuite(map(LiveDatabaseChecks, names)))
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
