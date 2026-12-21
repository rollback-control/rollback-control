"""
Conserved-Capacity Credit Exposure Ledger & Consumable Evidence Lots.
Satisfies Patent R7 [0106]–[0109], [0113]–[0122], [0127]–[0129], and Claim 14.
Enforces nonnegative quantities, SQLite-persisted transactional cap admission across
pending + confirmed + policy-counted issuer exposure, consumable evidence lot allocations,
trace reference vs customer-credit separation, manifest-registered issuer-posting verification,
and shortfall handling.
"""

import logging
from typing import Any

from rollback_control.core.cache import BoundedLRUCache
from rollback_control.core.compiler import EvidenceVerifierRegistry
from rollback_control.core.observability import (
    METRIC_EXPOSURE_EVENTS,
    SafeTelemetrySink,
    TelemetrySink,
    emit_structured_log,
    wrap_telemetry,
)
from rollback_control.core.predicates import PredicateLeaf, PredicateNode, compute_subject_set_digest
from rollback_control.storage.protocol import StorageBackend

# Terminal processor statuses that confirm completed processor refund processing ([0119], Probe 4 fix).
CONFIRMED_PROCESSOR_REFUND_STATUSES = frozenset({"SUCCEEDED", "COMPLETED"})

# `credit_route` of a bank credit created by the platform refund (as opposed to e.g. a "DISPUTE" credit).
REFUND_CREDIT_ROUTE = "REFUND"

_EXPOSURE_LOGGER = logging.getLogger("rollback_control.reconciliation.exposure")


TRACE_REFERENCE_TYPE_MAX = 32
TRACE_REFERENCE_VALUE_MAX = 128


def normalized_trace_reference(raw: Any) -> tuple[bool, tuple[str, str] | None]:
    """
    Reads a card-network trace reference such as `{"reference_type": "ARN", "reference_value": "7461..."}`.
    Returns (valid, (reference_type, reference_value)), stripped and upper-cased, so that a reference is stored and
    compared in one spelling (MySQL's default collation would otherwise treat "arn1" and "ARN1" as one key).
    Absent (None) is valid and gives None; anything else that is not such a mapping of short, non-blank strings
    without inner whitespace is invalid.
    """
    if raw is None:
        return True, None
    if not isinstance(raw, dict):
        return False, None
    ref_type, ref_value = raw.get("reference_type"), raw.get("reference_value")
    if not isinstance(ref_type, str) or not isinstance(ref_value, str):
        return False, None
    ref_type, ref_value = ref_type.strip().upper(), ref_value.strip().upper()
    if not ref_type or not ref_value or len(ref_type) > TRACE_REFERENCE_TYPE_MAX or len(ref_value) > TRACE_REFERENCE_VALUE_MAX:
        return False, None
    if any(ch.isspace() for ch in ref_type + ref_value):
        return False, None
    return True, (ref_type, ref_value)


class CreditExposureManager:
    """
    Manages conserved allowable credit capacity, consumable evidence lots, and
    external issuer credit overlap for dispute reconciliation.
    Accounts are keyed by composite multi-tenant scope (tenant_id, payment_id, currency, destination_scope) ([0108]).
    """
    def __init__(
        self,
        storage_engine: StorageBackend | None = None,
        verifier_registry: EvidenceVerifierRegistry | None = None,
        max_cache_entries: int = 1024,
        max_history_per_account: int = 256,
        telemetry: TelemetrySink | None = None
    ):
        if isinstance(max_history_per_account, bool) or not isinstance(max_history_per_account, int) or max_history_per_account < 1:
            raise ValueError(f"max_history_per_account must be an integer >= 1, got {max_history_per_account!r}")
        self.storage_engine: StorageBackend | None = storage_engine
        self.telemetry: SafeTelemetrySink = wrap_telemetry(telemetry)
        self.verifier_registry = verifier_registry or EvidenceVerifierRegistry(
            storage_engine=storage_engine,
            telemetry=self.telemetry
        )
        self._max_history_per_account = max_history_per_account
        self.accounts: BoundedLRUCache[tuple[str, str, str, str], dict[str, Any]] = BoundedLRUCache(max_size=max_cache_entries)
        self.evidence_lots: BoundedLRUCache[str, dict[str, Any]] = BoundedLRUCache(max_size=max_cache_entries)
        self._local_refund_confirmations: dict[tuple[str, str], dict[str, Any]] = {}

    def _append_history(self, acc: dict[str, Any], entry: dict[str, Any]) -> None:
        hist = acc.setdefault("allocation_history", [])
        hist.append(entry)
        if len(hist) > self._max_history_per_account:
            del hist[:len(hist) - self._max_history_per_account]

    def _find_local_account(
        self,
        payment_id: str,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None
    ) -> dict[str, Any] | None:
        for (t_id, p_id, cur, dest), acc in self.accounts.items():
            if p_id != payment_id:
                continue
            if tenant_id is not None and t_id != tenant_id:
                continue
            if currency is not None and cur != currency:
                continue
            if destination_scope is not None and dest != destination_scope:
                continue
            return acc
        return None

    def _apply_storage_row(self, row: dict[str, Any]) -> dict[str, Any]:
        key = (row["tenant_id"], row["resource_id"], row["currency"], row["destination_scope"])
        acc = self.accounts.get(key)
        if not acc:
            acc = {
                "payment_id": row["resource_id"],
                "tenant_id": row["tenant_id"],
                "currency": row["currency"],
                "destination_scope": row["destination_scope"],
                "max_allowable_credit": row["max_allowable_credit"],
                "allocations": {
                    "refund_pending": row["refund_pending"],
                    "processor_refund_confirmed": row["processor_refund_confirmed"]
                },
                "policy_counted_issuer_exposure": row["policy_counted_issuer_exposure"],
                "retained_overlap_exposure": row["retained_overlap_exposure"],
                "dispute_reconciliation_open": row["dispute_reconciliation_open"],
                "processor_status": row["processor_status"],
                "trace_reference": row["trace_reference"],
                "customer_credit_obligation_state": row["customer_credit_obligation_state"],
                "shortfall_conflict": row["shortfall_conflict"],
                "allocation_history": [],
                "exposure_revision": row["exposure_revision"]
            }
            self.accounts[key] = acc
        else:
            acc["max_allowable_credit"] = row["max_allowable_credit"]
            acc["allocations"]["refund_pending"] = row["refund_pending"]
            acc["allocations"]["processor_refund_confirmed"] = row["processor_refund_confirmed"]
            acc["policy_counted_issuer_exposure"] = row["policy_counted_issuer_exposure"]
            acc["retained_overlap_exposure"] = row["retained_overlap_exposure"]
            acc["dispute_reconciliation_open"] = row["dispute_reconciliation_open"]
            acc["processor_status"] = row["processor_status"]
            acc["trace_reference"] = row["trace_reference"]
            acc["customer_credit_obligation_state"] = row["customer_credit_obligation_state"]
            acc["shortfall_conflict"] = row["shortfall_conflict"]
            acc["exposure_revision"] = row["exposure_revision"]
        return acc

    def _sync_from_storage(
        self,
        payment_id: str,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None
    ) -> dict[str, Any] | None:
        if self.storage_engine:
            row = self.storage_engine.get_credit_exposure(
                payment_id, tenant_id=tenant_id, currency=currency, destination_scope=destination_scope
            )
            if row:
                return self._apply_storage_row(row)
        return self._find_local_account(payment_id, tenant_id=tenant_id, currency=currency, destination_scope=destination_scope)

    def _persist_account(self, acc: dict[str, Any], sim_time: int = 0):
        if self.storage_engine:
            self.storage_engine.persist_credit_exposure(
                resource_id=acc["payment_id"],
                currency=acc["currency"],
                max_allowable_credit=acc["max_allowable_credit"],
                refund_pending=acc["allocations"]["refund_pending"],
                processor_refund_confirmed=acc["allocations"]["processor_refund_confirmed"],
                retained_overlap_exposure=acc["retained_overlap_exposure"],
                sim_time=sim_time,
                tenant_id=acc["tenant_id"],
                destination_scope=acc["destination_scope"],
                policy_counted_issuer_exposure=acc["policy_counted_issuer_exposure"],
                dispute_reconciliation_open=acc["dispute_reconciliation_open"],
                shortfall_conflict=acc["shortfall_conflict"],
                processor_status=acc["processor_status"],
                trace_reference=acc["trace_reference"],
                customer_credit_obligation_state=acc["customer_credit_obligation_state"],
                exposure_revision=acc["exposure_revision"]
            )

    def initialize_account(
        self,
        payment_id: str,
        max_allowable_credit: int,
        currency: str = "USD",
        tenant_id: str = "tenant_mkt",
        destination_scope: str = "default_customer_dest",
        sim_time: int = 0
    ):
        """
        Registers a payment and the most that may be refunded for it. Registering it again is safe: only the limit can
        change, while earlier refunds still count and a dispute block stays.
        """
        if not isinstance(max_allowable_credit, int) or max_allowable_credit <= 0:
            raise ValueError("max_allowable_credit must be a positive integer")
        key = (tenant_id, payment_id, currency, destination_scope)
        known = self.accounts.get(key)
        if known is not None and self.storage_engine is None:
            if known["max_allowable_credit"] != max_allowable_credit:
                known["max_allowable_credit"] = max_allowable_credit
                known["exposure_revision"] += 1
            return
        acc: dict[str, Any] = {
            "payment_id": payment_id,
            "tenant_id": tenant_id,
            "currency": currency,
            "destination_scope": destination_scope,
            "max_allowable_credit": int(max_allowable_credit),
            "allocations": {
                "refund_pending": 0,
                "processor_refund_confirmed": 0
            },
            "policy_counted_issuer_exposure": 0,
            "retained_overlap_exposure": 0,
            "dispute_reconciliation_open": False,
            "processor_status": "NONE",
            "trace_reference": None,
            "customer_credit_obligation_state": "OPEN",
            "shortfall_conflict": False,
            "allocation_history": [],
            "exposure_revision": 1
        }
        if known is None:
            self.accounts[key] = acc
        self._persist_account(acc, sim_time=sim_time)
        # Show what storage kept: earlier refunds, and a dispute that may be older than this account.
        self._sync_from_storage(payment_id, tenant_id=tenant_id, currency=currency, destination_scope=destination_scope)

    def current_total_exposure(
        self,
        payment_id: str,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None
    ) -> int:
        acc = self._sync_from_storage(payment_id, tenant_id=tenant_id, currency=currency, destination_scope=destination_scope)
        if not acc:
            return 0
        return (
            acc["allocations"]["refund_pending"]
            + acc["allocations"]["processor_refund_confirmed"]
            + acc.get("policy_counted_issuer_exposure", 0)
        )

    def allocate_pending_refund(
        self,
        payment_id: str,
        amount: int,
        sim_time: int = 0,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None
    ) -> bool:
        """
        Transactional admission rule ([0106], [0108], Claim 14):
        1. Strictly positive integer amounts (> 0).
        2. Active dispute reconciliation or shortfall conflict blocks additional credit.
        3. Confirmed + pending + policy-counted issuer exposure + amount <= max_allowable_credit.
        """
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            self.telemetry.increment(METRIC_EXPOSURE_EVENTS, tags={"event": "allocate_pending", "outcome": "rejected"})
            return False
        if self.storage_engine:
            ok, row = self.storage_engine.atomic_allocate_pending_refund(
                payment_id,
                amount,
                sim_time=sim_time,
                tenant_id=tenant_id,
                currency=currency,
                destination_scope=destination_scope
            )
            if row:
                synced_acc = self._apply_storage_row(row)
                if ok:
                    self._append_history(synced_acc, {"action": "RESERVE_PENDING", "amount": amount})
            self.telemetry.increment(
                METRIC_EXPOSURE_EVENTS,
                tags={"event": "allocate_pending", "outcome": "approved" if ok else "rejected"},
            )
            if not ok:
                emit_structured_log(
                    _EXPOSURE_LOGGER,
                    logging.WARNING,
                    "CREDIT_EXPOSURE_ALLOCATION_REJECTED",
                    payment_id=payment_id,
                    tenant_id=tenant_id,
                    amount=amount,
                    sim_time=sim_time,
                )
            return ok
        acc = self._find_local_account(payment_id, tenant_id=tenant_id, currency=currency, destination_scope=destination_scope)
        if not acc:
            self.telemetry.increment(METRIC_EXPOSURE_EVENTS, tags={"event": "allocate_pending", "outcome": "rejected"})
            return False
        if acc.get("dispute_reconciliation_open", False) or acc.get("shortfall_conflict", False):
            self.telemetry.increment(METRIC_EXPOSURE_EVENTS, tags={"event": "allocate_pending", "outcome": "rejected"})
            emit_structured_log(
                _EXPOSURE_LOGGER,
                logging.WARNING,
                "CREDIT_EXPOSURE_ALLOCATION_REJECTED",
                payment_id=payment_id,
                tenant_id=tenant_id,
                amount=amount,
                reason="DISPUTE_OR_SHORTFALL_BLOCK",
            )
            return False
        current_total = (
            acc["allocations"]["refund_pending"]
            + acc["allocations"]["processor_refund_confirmed"]
            + acc.get("policy_counted_issuer_exposure", 0)
        )
        if current_total + amount > acc["max_allowable_credit"]:
            self.telemetry.increment(METRIC_EXPOSURE_EVENTS, tags={"event": "allocate_pending", "outcome": "rejected"})
            emit_structured_log(
                _EXPOSURE_LOGGER,
                logging.WARNING,
                "CREDIT_EXPOSURE_ALLOCATION_REJECTED",
                payment_id=payment_id,
                tenant_id=tenant_id,
                amount=amount,
                reason="CAP_EXCEEDED",
            )
            return False
        acc["allocations"]["refund_pending"] += amount
        acc["retained_overlap_exposure"] = (
            acc["allocations"]["refund_pending"]
            + acc["allocations"]["processor_refund_confirmed"]
            + acc["policy_counted_issuer_exposure"]
        )
        acc["exposure_revision"] += 1
        self._append_history(acc, {"action": "RESERVE_PENDING", "amount": amount})
        self.telemetry.increment(METRIC_EXPOSURE_EVENTS, tags={"event": "allocate_pending", "outcome": "approved"})
        return True

    @staticmethod
    def _resolve_processor_refund_id(
        processor_refund_id: str | None,
        trace_reference: dict[str, Any] | None,
    ) -> tuple[bool, str | None]:
        if processor_refund_id is not None:
            if not isinstance(processor_refund_id, str) or not processor_refund_id.strip():
                return False, None
            return True, processor_refund_id.strip()
        if isinstance(trace_reference, dict):
            raw = trace_reference.get("processor_refund_id")
            if raw is None:
                raw = trace_reference.get("refund_id")
            if raw is not None:
                if not isinstance(raw, str) or not raw.strip():
                    return False, None
                return True, raw.strip()
        return True, None

    def confirm_processor_refund(
        self,
        payment_id: str,
        amount: int,
        trace_reference: dict[str, Any] | None = None,
        provider_status: str = "SUCCEEDED",
        sim_time: int = 0,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None,
        processor_refund_id: str | None = None,
    ) -> bool:
        """
        Confirms a previously reserved pending platform refund ([0108], [0119], [0127], Claim 14):
        - Rejects non-terminal/failed statuses (PENDING, FAILED, CANCELED, ACTION_REQUIRED):
          records raw status/reference WITHOUT promoting pending -> confirmed (Probe 4 fix).
        - For SUCCEEDED/COMPLETED, moves pending -> confirmed without double counting and
          records processor status and optional trace reference (ARN) WITHOUT resolving
          the customer-credit obligation!
        - When `processor_refund_id` is supplied (explicitly or inside `trace_reference`),
          applies the balance mutation ONLY on the first confirmed transition for that
          refund ID; repeated receipts for the same refund ID are idempotent across restarts.
        """
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            return False
        valid_refund_id, resolved_refund_id = self._resolve_processor_refund_id(
            processor_refund_id, trace_reference
        )
        if not valid_refund_id:
            return False
        normalized_status = str(provider_status or "").strip().upper()
        if self.storage_engine:
            prev_acc = self._find_local_account(
                payment_id, tenant_id=tenant_id, currency=currency, destination_scope=destination_scope
            )
            prev_rev = prev_acc.get("exposure_revision") if prev_acc else None
            ok, row = self.storage_engine.atomic_confirm_processor_refund(
                payment_id,
                amount,
                trace_reference=trace_reference,
                provider_status=provider_status,
                sim_time=sim_time,
                tenant_id=tenant_id,
                currency=currency,
                destination_scope=destination_scope,
                processor_refund_id=resolved_refund_id,
            )
            if row:
                synced_acc = self._apply_storage_row(row)
                if ok:
                    action = (
                        "CONFIRM_PROCESSOR_REFUND_IDEMPOTENT_REPLAY"
                        if resolved_refund_id is not None and prev_rev is not None and row["exposure_revision"] == prev_rev
                        else "CONFIRM_PROCESSOR_REFUND"
                    )
                    self._append_history(synced_acc, {
                        "action": action,
                        "processor_refund_id": resolved_refund_id,
                        "amount": amount,
                        "provider_status": normalized_status,
                        "trace_reference": trace_reference
                    })
                elif normalized_status not in CONFIRMED_PROCESSOR_REFUND_STATUSES:
                    self._append_history(synced_acc, {
                        "action": "RECORD_NON_CONFIRMED_PROCESSOR_STATUS",
                        "processor_refund_id": resolved_refund_id,
                        "amount": amount,
                        "provider_status": synced_acc["processor_status"],
                        "trace_reference": trace_reference
                    })
            return ok
        acc = self._find_local_account(payment_id, tenant_id=tenant_id, currency=currency, destination_scope=destination_scope)
        if not acc:
            return False

        receipt_key = (acc["tenant_id"], resolved_refund_id) if resolved_refund_id is not None else None
        existing_receipt = self._local_refund_confirmations.get(receipt_key) if receipt_key is not None else None
        if existing_receipt is not None:
            scope_matches = (
                existing_receipt["resource_id"] == acc["payment_id"]
                and existing_receipt["currency"] == acc["currency"]
                and existing_receipt["destination_scope"] == acc["destination_scope"]
            )
            if not scope_matches:
                return False
            if existing_receipt["confirmed"]:
                if normalized_status not in CONFIRMED_PROCESSOR_REFUND_STATUSES:
                    return False
                if existing_receipt["amount"] != amount:
                    return False
                if trace_reference is not None and not existing_receipt.get("trace_reference"):
                    existing_receipt["trace_reference"] = dict(trace_reference)
                    if not acc.get("trace_reference"):
                        acc["trace_reference"] = dict(trace_reference)
                self._append_history(acc, {
                    "action": "CONFIRM_PROCESSOR_REFUND_IDEMPOTENT_REPLAY",
                    "processor_refund_id": resolved_refund_id,
                    "amount": amount,
                    "provider_status": normalized_status,
                    "trace_reference": trace_reference
                })
                return True

        if normalized_status not in CONFIRMED_PROCESSOR_REFUND_STATUSES:
            # [0119]: Pending, failed, canceled or action-required status cannot be mapped to completed processing
            if receipt_key is not None:
                self._local_refund_confirmations[receipt_key] = {
                    "tenant_id": acc["tenant_id"],
                    "processor_refund_id": resolved_refund_id,
                    "resource_id": acc["payment_id"],
                    "currency": acc["currency"],
                    "destination_scope": acc["destination_scope"],
                    "amount": amount,
                    "provider_status": normalized_status or "UNKNOWN",
                    "confirmed": False,
                    "trace_reference": (
                        dict(trace_reference)
                        if trace_reference is not None
                        else (existing_receipt.get("trace_reference") if existing_receipt else None)
                    ),
                    "confirmed_at": None,
                    "updated_at": sim_time,
                }
            acc["processor_status"] = normalized_status or "UNKNOWN"
            if trace_reference is not None:
                acc["trace_reference"] = dict(trace_reference)
            acc["exposure_revision"] += 1
            self._append_history(acc, {
                "action": "RECORD_NON_CONFIRMED_PROCESSOR_STATUS",
                "processor_refund_id": resolved_refund_id,
                "amount": amount,
                "provider_status": acc["processor_status"],
                "trace_reference": trace_reference
            })
            return False

        pending = acc["allocations"]["refund_pending"]
        confirmed = acc["allocations"]["processor_refund_confirmed"]

        if pending >= amount:
            acc["allocations"]["refund_pending"] -= amount
            acc["allocations"]["processor_refund_confirmed"] += amount
        else:
            unreserved_delta = amount - pending
            if (pending + confirmed + unreserved_delta) > acc["max_allowable_credit"]:
                return False
            acc["allocations"]["refund_pending"] = 0
            acc["allocations"]["processor_refund_confirmed"] += amount

        if receipt_key is not None:
            self._local_refund_confirmations[receipt_key] = {
                "tenant_id": acc["tenant_id"],
                "processor_refund_id": resolved_refund_id,
                "resource_id": acc["payment_id"],
                "currency": acc["currency"],
                "destination_scope": acc["destination_scope"],
                "amount": amount,
                "provider_status": normalized_status,
                "confirmed": True,
                "trace_reference": (
                    dict(trace_reference)
                    if trace_reference is not None
                    else (existing_receipt.get("trace_reference") if existing_receipt else None)
                ),
                "confirmed_at": sim_time,
                "updated_at": sim_time,
            }

        acc["processor_status"] = normalized_status
        if trace_reference is not None:
            acc["trace_reference"] = dict(trace_reference)
        acc["retained_overlap_exposure"] = (
            acc["allocations"]["refund_pending"]
            + acc["allocations"]["processor_refund_confirmed"]
            + acc["policy_counted_issuer_exposure"]
        )
        acc["exposure_revision"] += 1
        self._append_history(acc, {
            "action": "CONFIRM_PROCESSOR_REFUND",
            "processor_refund_id": resolved_refund_id,
            "amount": amount,
            "provider_status": normalized_status,
            "trace_reference": trace_reference
        })
        return True

    def record_issuer_dispute_overlap(
        self,
        payment_id: str,
        dispute_amount: int,
        dispute_id: str = "disp_default",
        sim_time: int = 0,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None
    ) -> bool:
        """
        Records an authenticated dispute notification as dispute evidence and a separately
        typed policy-counted exposure estimate rather than proof of issuer posting ([0107]–[0108], Claim 14).
        """
        if isinstance(dispute_amount, bool) or not isinstance(dispute_amount, int) or dispute_amount <= 0:
            return False
        if self.storage_engine:
            ok, row = self.storage_engine.atomic_record_issuer_dispute_overlap(
                payment_id,
                dispute_amount,
                sim_time=sim_time,
                tenant_id=tenant_id,
                currency=currency,
                destination_scope=destination_scope
            )
            if ok and row:
                synced_acc = self._apply_storage_row(row)
                self._append_history(synced_acc, {
                    "action": "RECORD_DISPUTE_EXPOSURE_ESTIMATE",
                    "dispute_id": dispute_id,
                    "estimate_amount": dispute_amount
                })
                self.telemetry.increment(METRIC_EXPOSURE_EVENTS, tags={"event": "dispute_overlap", "outcome": "recorded"})
                emit_structured_log(
                    _EXPOSURE_LOGGER,
                    logging.WARNING,
                    "DISPUTE_EXPOSURE_OVERLAP_RECORDED",
                    payment_id=payment_id,
                    dispute_id=dispute_id,
                    dispute_amount=dispute_amount,
                    sim_time=sim_time,
                )
            return ok
        acc = self._find_local_account(payment_id, tenant_id=tenant_id, currency=currency, destination_scope=destination_scope)
        if not acc:
            return False
        acc["policy_counted_issuer_exposure"] = dispute_amount
        acc["dispute_reconciliation_open"] = True
        total_platform = acc["allocations"]["refund_pending"] + acc["allocations"]["processor_refund_confirmed"]
        acc["retained_overlap_exposure"] = total_platform + dispute_amount
        acc["exposure_revision"] += 1
        acc["allocation_history"].append({
            "action": "RECORD_DISPUTE_EXPOSURE_ESTIMATE",
            "dispute_id": dispute_id,
            "estimate_amount": dispute_amount
        })
        return True

    @staticmethod
    def names_expected_credit(expected_credit_effect_id: str | None, expected_route: str | None) -> bool:
        """True when the caller supplied a non-blank credit-effect identity or route, and no blank one."""
        supplied = [v for v in (expected_credit_effect_id, expected_route) if v is not None]
        return bool(supplied) and all(isinstance(v, str) and v.strip() for v in supplied)

    def verify_issuer_posting_evidence(
        self,
        payment_id: str,
        posting_evidence: dict[str, Any],
        current_time: int = 0,
        expected_amount: int | None = None,
        expected_credit_effect_id: str | None = None,
        expected_route: str | None = None,
        tenant_id: str | None = None
    ) -> tuple[bool, dict[str, Any] | None]:
        """
        Pure verification step for issuer-posting evidence route (840/841) through VERIFIER_ISSUER_POSTING_FINAL,
        returning (True, account_dict) without mutating storage so callers can commit atomically with obligations.
        See check_issuer_posting_evidence() for the rules and the reason a posting is refused.
        """
        reason, acc = self.check_issuer_posting_evidence(
            payment_id, posting_evidence, current_time, expected_amount, expected_credit_effect_id,
            expected_route, tenant_id,
        )
        return (True, acc) if reason is None else (False, None)

    def check_issuer_posting_evidence(
        self,
        payment_id: str,
        posting_evidence: dict[str, Any],
        current_time: int = 0,
        expected_amount: int | None = None,
        expected_credit_effect_id: str | None = None,
        expected_route: str | None = None,
        tenant_id: str | None = None
    ) -> tuple[str | None, dict[str, Any] | None]:
        """
        Returns (None, account_dict) when the posting proves the expected credit, else (reason, None).

        The caller must name the credit it expects (`expected_credit_effect_id`, `expected_route`, or both):
        a bank dispute credit can match the refund's payment, amount, currency and destination exactly, so
        those fields alone never identify the refund (Claim 14). Without an expectation it fails closed.

        The posted amount must equal the expected amount exactly. A smaller posting leaves money owed and a
        larger one pays too much; both are refused (POSTING_AMOUNT_SHORT / POSTING_AMOUNT_EXCESS) so that the
        refund stays open for review. Postings are never added up. Without `expected_amount` the confirmed
        processor refund, or else the payment's limit, is the expected amount.
        """
        if not self.names_expected_credit(expected_credit_effect_id, expected_route):
            return "EXPECTED_CREDIT_IDENTITY_REQUIRED", None

        acc = self._sync_from_storage(
            payment_id,
            tenant_id=tenant_id or posting_evidence.get("tenant_id"),
            currency=posting_evidence.get("currency"),
            destination_scope=posting_evidence.get("destination_scope")
        )
        if not acc:
            return "CREDIT_ACCOUNT_NOT_FOUND", None

        # Require explicit destination_scope and credit_effect_id (Fixes I-12, Claim 14)
        if not posting_evidence.get("destination_scope") or not posting_evidence.get("credit_effect_id"):
            return "POSTING_IDENTITY_MISSING", None
        if posting_evidence.get("destination_scope") != acc["destination_scope"]:
            return "POSTING_DESTINATION_MISMATCH", None
        if expected_credit_effect_id is not None and posting_evidence.get("credit_effect_id") != expected_credit_effect_id:
            return "POSTING_CREDIT_EFFECT_MISMATCH", None
        if expected_route is not None and posting_evidence.get("credit_route") != expected_route:
            return "POSTING_ROUTE_MISMATCH", None
        if "trace_reference" in posting_evidence and not normalized_trace_reference(
            posting_evidence["trace_reference"]
        )[0]:
            return "POSTING_TRACE_REFERENCE_INVALID", None

        raw_amount = posting_evidence.get("amount", 0)
        if isinstance(raw_amount, bool) or not isinstance(raw_amount, int) or raw_amount <= 0:
            return "POSTING_AMOUNT_INVALID", None
        if expected_amount is not None:
            if isinstance(expected_amount, bool) or not isinstance(expected_amount, int) or expected_amount <= 0:
                return "EXPECTED_AMOUNT_INVALID", None
            target_amount = expected_amount
        else:
            confirmed = acc["allocations"].get("processor_refund_confirmed", 0)
            target_amount = confirmed if confirmed > 0 else acc["max_allowable_credit"]
        _, _, subj_digest = compute_subject_set_digest([payment_id])
        predicate_tree = PredicateNode(
            operator="AND",
            children=[
                PredicateNode(
                    operator="LEAF",
                    leaf=PredicateLeaf(
                        verifier_id="VERIFIER_ISSUER_POSTING_FINAL",
                        expected_authority="ISSUER_BANK_POSTING_AUTHORITY_V1",
                        tenant_id=acc["tenant_id"],
                        subject_set_digest=subj_digest,
                        field_path="payment_id",
                        comparator="TYPED_EQUALITY",
                        typed_expected_value=payment_id
                    )
                ),
                PredicateNode(
                    operator="LEAF",
                    leaf=PredicateLeaf(
                        verifier_id="VERIFIER_ISSUER_POSTING_FINAL",
                        expected_authority="ISSUER_BANK_POSTING_AUTHORITY_V1",
                        tenant_id=acc["tenant_id"],
                        subject_set_digest=subj_digest,
                        field_path="currency",
                        comparator="TYPED_EQUALITY",
                        typed_expected_value=acc["currency"]
                    )
                ),
                PredicateNode(
                    operator="LEAF",
                    leaf=PredicateLeaf(
                        verifier_id="VERIFIER_ISSUER_POSTING_FINAL",
                        expected_authority="ISSUER_BANK_POSTING_AUTHORITY_V1",
                        tenant_id=acc["tenant_id"],
                        subject_set_digest=subj_digest,
                        field_path="destination_scope",
                        comparator="TYPED_EQUALITY",
                        typed_expected_value=acc["destination_scope"]
                    )
                ),
                PredicateNode(
                    operator="LEAF",
                    leaf=PredicateLeaf(
                        verifier_id="VERIFIER_ISSUER_POSTING_FINAL",
                        expected_authority="ISSUER_BANK_POSTING_AUTHORITY_V1",
                        tenant_id=acc["tenant_id"],
                        subject_set_digest=subj_digest,
                        field_path="finality",
                        comparator="TYPED_EQUALITY",
                        typed_expected_value="FINAL"
                    )
                ),
            ]
        )

        ok, _ = self.verifier_registry.verify_evidence(
            participant_id="service_issuer_posting_v1",
            verifier_id="VERIFIER_ISSUER_POSTING_FINAL",
            predicate_tree=predicate_tree,
            evidence=posting_evidence,
            current_time=current_time,
            require_temporal_closure=True,
            require_proves_original_effect=True
        )
        if not ok:
            return "POSTING_EVIDENCE_REJECTED", None
        # Compared only after the posting is authenticated, so a short or excess posting is a genuine FINAL bank
        # credit for this payment and may enter the held-credit review queue; a forged one never does.
        if raw_amount < target_amount:
            return "POSTING_AMOUNT_SHORT", None
        if raw_amount > target_amount:
            return "POSTING_AMOUNT_EXCESS", None
        return None, acc

    def verify_and_record_issuer_posting(
        self,
        payment_id: str,
        posting_evidence: dict[str, Any],
        current_time: int = 0,
        expected_amount: int | None = None,
        expected_credit_effect_id: str | None = None,
        expected_route: str | None = None,
        tenant_id: str | None = None
    ) -> bool:
        """
        Evaluates optional issuer-posting evidence route (840/841) through VERIFIER_ISSUER_POSTING_FINAL
        and persists the RESOLVED customer_credit_obligation_state on the exposure record.
        """
        ok, acc = self.verify_issuer_posting_evidence(
            payment_id=payment_id,
            posting_evidence=posting_evidence,
            current_time=current_time,
            expected_amount=expected_amount,
            expected_credit_effect_id=expected_credit_effect_id,
            expected_route=expected_route,
            tenant_id=tenant_id
        )
        if not ok or acc is None:
            return False

        if self.storage_engine:
            marked, row = self.storage_engine.atomic_mark_issuer_posting_resolved(
                payment_id,
                sim_time=current_time,
                tenant_id=acc["tenant_id"],
                currency=acc["currency"],
                destination_scope=acc["destination_scope"]
            )
            if not marked or not row:
                return False
            acc = self._apply_storage_row(row)
        else:
            acc["customer_credit_obligation_state"] = "RESOLVED"
            acc["exposure_revision"] += 1
        self._append_history(acc, {
            "action": "ISSUER_POSTING_VERIFIED_FINAL",
            "credit_effect_id": posting_evidence["credit_effect_id"],
            "amount": posting_evidence["amount"]
        })
        return True

    def register_evidence_lot(
        self,
        lot_id: str,
        tenant_id: str,
        source_authority: str,
        source_effect_id: str,
        currency: str,
        amount_minor_units: int,
        evidence_id: str,
        state: str = "FINAL",
        subject_scope: dict[str, Any] | None = None,
        source_sequence: int = 1,
        verification_revision: int = 1,
        sim_time: int = 0
    ) -> dict[str, Any]:
        """Registers a consumable evidence lot keyed by (tenant, source_authority, source_effect_id, currency) ([0106])."""
        if isinstance(amount_minor_units, bool) or not isinstance(amount_minor_units, int) or amount_minor_units <= 0:
            raise ValueError("amount_minor_units must be a positive integer")
        lot = {
            "lot_id": lot_id,
            "tenant_id": tenant_id,
            "source_authority": source_authority,
            "source_effect_id": source_effect_id,
            "currency": currency,
            "subject_scope": subject_scope or {},
            "amount_minor_units": amount_minor_units,
            "source_sequence": source_sequence,
            "evidence_id": evidence_id,
            "state": state,
            "verification_revision": verification_revision
        }
        self.evidence_lots[lot_id] = lot
        if self.storage_engine:
            self.storage_engine.persist_evidence_lot(lot, sim_time=sim_time)
        return lot

    def allocate_from_evidence_lot(
        self,
        allocation_id: str,
        lot_id: str,
        tenant_id: str,
        exec_id: str,
        obligation_id: str,
        successor_occurrence_id: str,
        quantity: int,
        sim_time: int = 0
    ) -> tuple[bool, str]:
        """Enforces transactional admission limits on consumable evidence lots (Claim 14, [0106])."""
        if not self.storage_engine:
            return False, "TRANSACTIONAL_STORAGE_REQUIRED"
        return self.storage_engine.atomic_allocate_lot(
            allocation_id=allocation_id,
            lot_id=lot_id,
            tenant_id=tenant_id,
            exec_id=exec_id,
            obligation_id=obligation_id,
            successor_occurrence_id=successor_occurrence_id,
            quantity=quantity,
            sim_time=sim_time
        )

    def increase_evidence_lot_allocation(
        self,
        allocation_id: str,
        delta_quantity: int,
        sim_time: int = 0,
        tenant_id: str | None = None
    ) -> tuple[bool, str]:
        """Enforces transactional admission limits on INCREASED quantity allocations (Claim 14, [0106])."""
        if not self.storage_engine:
            return False, "TRANSACTIONAL_STORAGE_REQUIRED"
        return self.storage_engine.atomic_increase_lot_allocation(
            allocation_id=allocation_id,
            delta_quantity=delta_quantity,
            sim_time=sim_time,
            tenant_id=tenant_id
        )

    def record_reversal_or_shortfall(
        self,
        payment_id: str,
        reduced_capacity: int,
        sim_time: int = 0,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None
    ):
        """Handles later evidence correction or reversal below already allocated quantity ([0109])."""
        if self.storage_engine:
            row = self.storage_engine.atomic_record_reversal_or_shortfall(
                payment_id,
                reduced_capacity,
                sim_time=sim_time,
                tenant_id=tenant_id,
                currency=currency,
                destination_scope=destination_scope
            )
            if row:
                synced_acc = self._apply_storage_row(row)
                allocated = synced_acc["allocations"]["refund_pending"] + synced_acc["allocations"]["processor_refund_confirmed"]
                self._append_history(synced_acc, {
                    "action": "EVIDENCE_REVERSAL_SHORTFALL",
                    "new_capacity": reduced_capacity,
                    "allocated": allocated
                })
                outcome = "shortfall_conflict" if synced_acc.get("shortfall_conflict") else "capacity_reduced"
                self.telemetry.increment(METRIC_EXPOSURE_EVENTS, tags={"event": "reversal_shortfall", "outcome": outcome})
                if synced_acc.get("shortfall_conflict"):
                    emit_structured_log(
                        _EXPOSURE_LOGGER,
                        logging.WARNING,
                        "CREDIT_EXPOSURE_SHORTFALL_CONFLICT",
                        payment_id=payment_id,
                        reduced_capacity=reduced_capacity,
                        allocated=allocated,
                        sim_time=sim_time,
                    )
            return
        acc = self._find_local_account(payment_id, tenant_id=tenant_id, currency=currency, destination_scope=destination_scope)
        if not acc:
            return
        allocated = acc["allocations"]["refund_pending"] + acc["allocations"]["processor_refund_confirmed"]
        acc["max_allowable_credit"] = max(0, int(reduced_capacity))
        if allocated > acc["max_allowable_credit"]:
            acc["shortfall_conflict"] = True
        acc["exposure_revision"] += 1
        self._append_history(acc, {
            "action": "EVIDENCE_REVERSAL_SHORTFALL",
            "new_capacity": reduced_capacity,
            "allocated": allocated
        })
        outcome = "shortfall_conflict" if acc.get("shortfall_conflict") else "capacity_reduced"
        self.telemetry.increment(METRIC_EXPOSURE_EVENTS, tags={"event": "reversal_shortfall", "outcome": outcome})
        if acc.get("shortfall_conflict"):
            emit_structured_log(
                _EXPOSURE_LOGGER,
                logging.WARNING,
                "CREDIT_EXPOSURE_SHORTFALL_CONFLICT",
                payment_id=payment_id,
                reduced_capacity=reduced_capacity,
                allocated=allocated,
                sim_time=sim_time,
            )

    def get_summary(
        self,
        payment_id: str,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None
    ) -> dict[str, Any] | None:
        return self._sync_from_storage(payment_id, tenant_id=tenant_id, currency=currency, destination_scope=destination_scope)
