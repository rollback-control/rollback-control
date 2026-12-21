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


    def _race_jobs(
        self, cfg: StorageConfig, rule: str, jobs: dict[str, Callable[[emulated.CoordinatorLedger], dict[str, Any]]]
    ) -> dict[str, dict[str, Any]]:
        """Like `_race()`, but returns each result under the name of its job."""
        results = self._race(cfg, rule, [
            lambda coord, name=name, job=job: {**job(coord), "job": name} for name, job in jobs.items()
        ])
        by_job = {str(r.get("job")): r for r in results}
        self.assertEqual(set(by_job), set(jobs), results)
        return by_job

    def test_live_race_between_two_dispute_corrections(self) -> None:
        """Whichever correction is saved first, the newer signed notice (sequence 3) decides the amount."""
        for connection in self.connections:
            with (
                self.subTest(engine=connection.backend),
                throwaway_database(connection) as cfg,
                create_storage_engine(cfg) as engine,
            ):
                coord = emulated.CoordinatorLedger(storage_engine=engine)
                coord.sim_time = 10
                for number in range(RACE_ROUNDS):
                    payment, dispute, exec_id = f"pay_{number}", f"d_{number}", f"e_{number}"
                    coord.exposure_manager.initialize_account(payment, 400, "USD", tenant_id="t")
                    first = self._notify_dispute(coord, dispute, 100, payment=payment, exec_id=exec_id)
                    self.assertTrue(first["success"], first)
                    results = self._race_jobs(cfg, "dispute_notice_refusal", {
                        f"seq{seq}": lambda worker, amount=amount, seq=seq, dispute=dispute, payment=payment, exec_id=exec_id: (
                            self._notify_dispute(
                                worker, dispute, amount, payment=payment, exec_id=exec_id, sequence=seq
                            )
                        )
                        # The thread started first usually takes the lock first, so alternate the order: odd rounds
                        # save the newer correction first, and the older one must then be refused, not applied.
                        for amount, seq in ((120, 2), (90, 3))[:: 1 if number % 2 == 0 else -1]
                    })
                    self.assertTrue(results["seq3"]["success"], results)
                    # The older correction is applied only if it came first; otherwise the verifier or the
                    # storage check refuses it, and it can never replace the newer amount.
                    self.assertIn(
                        str(results["seq2"].get("error")),
                        {"None", "DISPUTE_AUTHENTICATION_FAILED", "DISPUTE_NOTICE_SUPERSEDED"},
                        results,
                    )
                    self._assert_dispute_exposure(engine, 90, payment)

    def test_live_older_correction_verified_first_but_saved_last_is_refused(self) -> None:
        """The window the storage check guards: the older correction passes the verifier before the newer one
        arrives, but reaches the database only after the newer one was committed. It must be refused there."""
        for connection in self.connections:
            with (
                self.subTest(engine=connection.backend),
                throwaway_database(connection) as cfg,
                create_storage_engine(cfg) as engine,
            ):
                coord = emulated.CoordinatorLedger(storage_engine=engine)
                coord.sim_time = 10
                for number in range(RACE_ROUNDS):
                    payment, dispute, exec_id = f"pay_{number}", f"d_{number}", f"e_{number}"
                    coord.exposure_manager.initialize_account(payment, 400, "USD", tenant_id="t")
                    first = self._notify_dispute(coord, dispute, 100, payment=payment, exec_id=exec_id)
                    self.assertTrue(first["success"], first)

                    older_verified, newer_saved = threading.Event(), threading.Event()

                    def _older(worker: emulated.CoordinatorLedger, payment: str = payment, dispute: str = dispute,
                               exec_id: str = exec_id, older_verified: threading.Event = older_verified,
                               newer_saved: threading.Event = newer_saved) -> dict[str, Any]:
                        # Storage is called only after verification passed; it then waits for the newer notice.
                        save = worker.storage_engine.atomic_record_dispute_notification

                        def _late_save(*args: Any, **kwargs: Any) -> Any:
                            older_verified.set()
                            self.assertTrue(newer_saved.wait(timeout=30), "the newer correction was never saved")
                            return save(*args, **kwargs)

                        with mock.patch.object(worker.storage_engine, "atomic_record_dispute_notification", _late_save):
                            return self._notify_dispute(
                                worker, dispute, 120, payment=payment, exec_id=exec_id, sequence=2
                            )

                    def _newer(worker: emulated.CoordinatorLedger, payment: str = payment, dispute: str = dispute,
                               exec_id: str = exec_id, older_verified: threading.Event = older_verified,
                               newer_saved: threading.Event = newer_saved) -> dict[str, Any]:
                        self.assertTrue(older_verified.wait(timeout=30), "the older correction failed verification")
                        try:
                            return self._notify_dispute(
                                worker, dispute, 90, payment=payment, exec_id=exec_id, sequence=3
                            )
                        finally:
                            newer_saved.set()

                    results = self._race_jobs(cfg, "dispute_notice_refusal", {"seq2": _older, "seq3": _newer})
                    self.assertTrue(results["seq3"]["success"], results)
                    self.assertEqual(results["seq2"].get("error"), "DISPUTE_NOTICE_SUPERSEDED", results)
                    self._assert_dispute_exposure(engine, 90, payment)

    def test_live_race_between_a_route_only_credit_and_a_bound_credit(self) -> None:
        """Two refunds of one payment: the bound credit always closes its own refund; the route-only credit is
        held unless the bound credit was saved first, and then it closes only the refund that is left."""
        for connection in self.connections:
            with (
                self.subTest(engine=connection.backend),
                throwaway_database(connection) as cfg,
                create_storage_engine(cfg) as engine,
            ):
                for number in range(RACE_ROUNDS):
                    payment, e1, e2 = f"pay_{number}", f"e1_{number}", f"e2_{number}"
                    self._credit_ledger(engine, "t", payment, (e1, e2))
                    results = self._race_jobs(cfg, "issuer_credit_conflict", {
                        "route_only": lambda coord, payment=payment, e1=e1, number=number: self._post_credit(
                            coord, "t", payment, e1, f"c1_{number}", bind=False
                        ),
                        "bound": lambda coord, payment=payment, e2=e2, number=number: self._post_credit(
                            coord, "t", payment, e2, f"c2_{number}"
                        ),
                    })
                    states = {}
                    for exec_id in (e1, e2):
                        obligation = engine.get_obligation("t", exec_id, "REFUND_OB")
                        assert obligation is not None
                        states[exec_id] = obligation["state"]
                    self.assertTrue(results["bound"]["success"], results)
                    self.assertEqual(states[e2], "RESOLVED")
                    if results["route_only"]["success"]:
                        self.assertEqual(states[e1], "RESOLVED")
                    else:
                        self.assertEqual(results["route_only"]["error"], "AMBIGUOUS_CREDIT_HELD", results)
                        self.assertEqual(states[e1], "OPEN")

    def test_live_race_between_two_refunds_claiming_one_trace_reference(self) -> None:
        """Two workers record the same ARN for two refunds at once: one reference may name only one refund."""
        for connection in self.connections:
            for number in range(RACE_ROUNDS):
                # A refund keeps its first reference, so every round starts from two fresh refunds.
                with (
                    self.subTest(engine=connection.backend, round=number),
                    throwaway_database(connection) as cfg,
                    create_storage_engine(cfg) as engine,
                ):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1", "e2"))
                    for exec_id in ("e1", "e2"):
                        self._dispatched_refund(coord, exec_id)
                    order = ("e1", "e2") if number % 2 == 0 else ("e2", "e1")
                    results = self._race_jobs(cfg, "trace_reference_record_refusal", {
                        exec_id: lambda worker, exec_id=exec_id: self._record_reference(worker, exec_id, "ARN_RACE")
                        for exec_id in order
                    })
                    winners = [exec_id for exec_id, result in results.items() if result["success"]]
                    self.assertEqual(len(winners), 1, results)
                    loser = "e2" if winners == ["e1"] else "e1"
                    self.assertEqual(results[loser]["error"], "TRACE_REFERENCE_CONFLICT", results)
                    stored = engine.get_refund_trace_reference("t", "ARN", "ARN_RACE")
                    assert stored is not None
                    self.assertEqual(stored["execution_id"], winners[0])

    @staticmethod
    def _split(number: int) -> dict[str, Any]:
        """Approves round `number`'s two held postings. Bank credit IDs are unique, so each round has its own."""
        return {
            "decision": "APPROVE", "reason_code": "SPLIT_POSTINGS",
            "cited_credit_effect_ids": [f"c1_{number}", f"c2_{number}"],
            "credited_total": 200, "external_reference": "bank statement line 7",
        }

    def _held_split_refund(self, engine: StorageBackend, payment: str, exec_id: str, number: int) -> str:
        """A $200 refund whose bank credit arrived as $150 + $50, both held for review; returns the review ID."""
        coord = self._credit_ledger(engine, "t", payment, (exec_id,))
        review_id = str(self._post_credit(coord, "t", payment, exec_id, f"c1_{number}", amount=150)["review_id"])
        self._post_credit(coord, "t", payment, exec_id, f"c2_{number}", amount=50)
        return review_id

    def test_live_race_between_two_reviewers_deciding_one_review(self) -> None:
        """One reviewer approves while another rejects the same review: exactly one decision is applied."""
        for connection in self.connections:
            with (
                self.subTest(engine=connection.backend),
                throwaway_database(connection) as cfg,
                create_storage_engine(cfg) as engine,
            ):
                for number in range(RACE_ROUNDS):
                    exec_id = f"e_{number}"
                    review_id = self._held_split_refund(engine, f"pay_{number}", exec_id, number)
                    jobs: dict[str, Callable[[emulated.CoordinatorLedger], dict[str, Any]]] = {
                        "approve": lambda worker, review_id=review_id, number=number: self._decide(
                            worker, review_id, self._split(number), (self._ALICE,)
                        ),
                        "reject": lambda worker, review_id=review_id: self._decide(
                            worker, review_id, {"decision": "REJECT"}, (self._BOB,)
                        ),
                    }
                    if number % 2:
                        jobs = dict(reversed(jobs.items()))
                    results = self._race_jobs(cfg, "held_credit_review_refusal", jobs)
                    winners = [name for name, result in results.items() if result["success"]]
                    self.assertEqual(len(winners), 1, results)
                    obligation = engine.get_obligation("t", exec_id, "REFUND_OB")
                    assert obligation is not None
                    state = self._review_state(engine, review_id)[0]
                    if winners == ["approve"]:
                        self.assertEqual(results["reject"]["error"], "REVIEW_ALREADY_APPROVED", results)
                        self.assertEqual((state, obligation["state"]), ("APPROVED", "RESOLVED"))
                    else:
                        self.assertEqual(results["approve"]["error"], "REVIEW_NOT_OPEN", results)
                        self.assertEqual((state, obligation["state"]), ("REJECTED", "OPEN"))

    def test_live_race_between_a_review_close_and_a_late_exact_posting(self) -> None:
        """A reviewer closes the refund on its split postings while its exact posting arrives: one closes it."""
        for connection in self.connections:
            with (
                self.subTest(engine=connection.backend),
                throwaway_database(connection) as cfg,
                create_storage_engine(cfg) as engine,
            ):
                for number in range(RACE_ROUNDS):
                    payment, exec_id = f"pay_{number}", f"e_{number}"
                    review_id = self._held_split_refund(engine, payment, exec_id, number)
                    jobs: dict[str, Callable[[emulated.CoordinatorLedger], dict[str, Any]]] = {
                        "review": lambda worker, review_id=review_id, number=number: self._decide(
                            worker, review_id, self._split(number), (self._ALICE,)
                        ),
                        "posting": lambda worker, payment=payment, exec_id=exec_id, number=number: self._post_credit(
                            worker, "t", payment, exec_id, f"c3_{number}"
                        ),
                    }
                    if number % 2:
                        jobs = dict(reversed(jobs.items()))
                    results = self._race_jobs(cfg, "issuer_credit_conflict", jobs)
                    winners = [name for name, result in results.items() if result["success"]]
                    self.assertEqual(len(winners), 1, results)
                    obligation = engine.get_obligation("t", exec_id, "REFUND_OB")
                    assert obligation is not None
                    state = self._review_state(engine, review_id)[0]
                    if winners == ["review"]:
                        self.assertEqual(results["posting"]["error"], "REFUND_ALREADY_RESOLVED", results)
                        self.assertEqual(
                            (state, obligation["resolution_verifier"]), ("APPROVED", "VERIFIER_MANUAL_CREDIT_REVIEW")
                        )
                    else:
                        self.assertIn(results["review"]["error"], ("REVIEW_NOT_OPEN", "REFUND_ALREADY_RESOLVED"), results)
                        self.assertEqual(
                            (state, obligation["resolution_verifier"]), ("CLOSED_BY_POSTING", "VERIFIER_ISSUER_POSTING_FINAL")
                        )
                    self.assertEqual(obligation["state"], "RESOLVED")

    def test_live_race_for_one_held_credit_assigned_to_two_refunds(self) -> None:
        """Two reviewers assign the same held bank credit to two refunds of one payment: it closes only one."""
        for connection in self.connections:
            with (
                self.subTest(engine=connection.backend),
                throwaway_database(connection) as cfg,
                create_storage_engine(cfg) as engine,
            ):
                for number in range(RACE_ROUNDS):
                    payment, e1, e2 = f"pay_{number}", f"e1_{number}", f"e2_{number}"
                    coord = self._credit_ledger(engine, "t", payment, (e1, e2))
                    credit = f"c1_{number}"
                    reviews = {
                        exec_id: self._post_credit(coord, "t", payment, exec_id, credit, bind=False)["review_id"]
                        for exec_id in (e1, e2)
                    }
                    assign = {
                        "decision": "APPROVE", "reason_code": "CREDIT_ASSIGNED", "cited_credit_effect_ids": [credit],
                        "credited_total": 200, "external_reference": "issuer reply",
                    }
                    order = (e1, e2) if number % 2 == 0 else (e2, e1)
                    results = self._race_jobs(cfg, "issuer_credit_conflict", {
                        exec_id: lambda worker, review_id=reviews[exec_id], who=(
                            self._ALICE if exec_id == e1 else self._BOB
                        ), assign=assign: self._decide(worker, review_id, assign, (who,))
                        for exec_id in order
                    })
                    self.assertEqual(
                        sorted(str(r.get("error")) for r in results.values()), ["ISSUER_CREDIT_ALREADY_APPLIED", "None"]
                    )
                    states = sorted(
                        str((engine.get_obligation("t", exec_id, "REFUND_OB") or {}).get("state")) for exec_id in (e1, e2)
                    )
                    self.assertEqual(states, ["OPEN", "RESOLVED"])

    def test_live_race_between_registering_a_sent_refund_and_a_route_only_credit(self) -> None:
        """Refund e2 was sent before its obligation existed. One worker registers it while another offers a
        route-only credit to e1: before the registration e2 is a sent refund without an owner, after it an open
        refund, so the credit is held in every order and closes nothing."""
        for connection in self.connections:
            with (
                self.subTest(engine=connection.backend),
                throwaway_database(connection) as cfg,
                create_storage_engine(cfg) as engine,
            ):
                for number in range(RACE_ROUNDS):
                    payment, e1, e2 = f"pay_{number}", f"e1_{number}", f"e2_{number}"
                    coord = self._credit_ledger(engine, "t", payment, (e1,))
                    for exec_id in (e1, e2):
                        occurrence = f"refund_{exec_id}"
                        self.assertTrue(self._authorize_refund_occurrence(coord, exec_id, occurrence, payment)["success"])
                        self.assertTrue(coord.gate2_claim("t", exec_id, occurrence)["success"])
                    jobs: dict[str, Callable[[emulated.CoordinatorLedger], dict[str, Any]]] = {
                        "register": lambda worker, e2=e2, payment=payment: (
                            self._register_refund(worker, e2, payment=payment) or {"success": True}
                        ),
                        "credit": lambda worker, e1=e1, payment=payment, number=number: self._post_credit(
                            worker, "t", payment, e1, f"c_{number}", bind=False
                        ),
                    }
                    if number % 2:
                        jobs = dict(reversed(jobs.items()))
                    results = self._race_jobs(cfg, "ambiguous_credit_claimants", jobs)
                    self.assertTrue(results["register"]["success"], results)
                    self.assertEqual(results["credit"].get("error"), "AMBIGUOUS_CREDIT_HELD", results)
                    for exec_id in (e1, e2):
                        obligation = engine.get_obligation("t", exec_id, "REFUND_OB")
                        assert obligation is not None
                        self.assertEqual(obligation["state"], "OPEN")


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
