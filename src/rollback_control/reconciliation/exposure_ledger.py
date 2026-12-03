"""
Conserved-Capacity Credit Exposure Ledger & Consumable Evidence Lots.
Satisfies Patent R7 [0106]–[0109], [0113]–[0122], [0127]–[0129], and Claim 14.
Enforces nonnegative quantities, SQLite-persisted transactional cap admission across
pending + confirmed + policy-counted issuer exposure, consumable evidence lot allocations,
trace reference vs customer-credit separation, manifest-registered issuer-posting verification,
and shortfall handling.
"""

from typing import Dict, Any, Optional, Tuple

from rollback_control.core.compiler import EvidenceVerifierRegistry
from rollback_control.core.predicates import PredicateLeaf, PredicateNode, compute_subject_set_digest


class CreditExposureManager:
    """
    Manages conserved allowable credit capacity, consumable evidence lots, and
    external issuer credit overlap for dispute reconciliation.
    """
    def __init__(
        self,
        storage_engine: Optional[Any] = None,
        verifier_registry: Optional[EvidenceVerifierRegistry] = None
    ):
        self.storage_engine = storage_engine
        self.verifier_registry = verifier_registry or EvidenceVerifierRegistry()
        self.accounts: Dict[str, Dict[str, Any]] = {}
        self.evidence_lots: Dict[str, Dict[str, Any]] = {}

    def _sync_from_storage(self, payment_id: str) -> Optional[Dict[str, Any]]:
        if self.storage_engine:
            row = self.storage_engine.get_credit_exposure(payment_id)
            if row:
                acc = self.accounts.get(payment_id)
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
                    self.accounts[payment_id] = acc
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
        return self.accounts.get(payment_id)

    def _persist_account(self, acc: Dict[str, Any], sim_time: int = 0):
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
        if not isinstance(max_allowable_credit, int) or max_allowable_credit <= 0:
            raise ValueError("max_allowable_credit must be a positive integer")
        acc = {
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
        self.accounts[payment_id] = acc
        self._persist_account(acc, sim_time=sim_time)

    def current_total_exposure(self, payment_id: str) -> int:
        acc = self._sync_from_storage(payment_id)
        if not acc:
            return 0
        return (
            acc["allocations"]["refund_pending"]
            + acc["allocations"]["processor_refund_confirmed"]
            + acc.get("policy_counted_issuer_exposure", 0)
        )

    def allocate_pending_refund(self, payment_id: str, amount: int, sim_time: int = 0) -> bool:
        """
        Transactional admission rule ([0106], [0108], Claim 14):
        1. Strictly positive integer amounts (> 0).
        2. Active dispute reconciliation or shortfall conflict blocks additional credit.
        3. Confirmed + pending + policy-counted issuer exposure + amount <= max_allowable_credit.
        """
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            return False
        acc = self._sync_from_storage(payment_id)
        if not acc:
            return False
        if acc.get("dispute_reconciliation_open", False) or acc.get("shortfall_conflict", False):
            return False
        current_total = self.current_total_exposure(payment_id)
        if current_total + amount > acc["max_allowable_credit"]:
            return False
        acc["allocations"]["refund_pending"] += amount
        acc["retained_overlap_exposure"] = (
            acc["allocations"]["refund_pending"]
            + acc["allocations"]["processor_refund_confirmed"]
            + acc["policy_counted_issuer_exposure"]
        )
        acc["exposure_revision"] += 1
        acc["allocation_history"].append({"action": "RESERVE_PENDING", "amount": amount})
        self._persist_account(acc, sim_time=sim_time)
        return True

    def confirm_processor_refund(
        self,
        payment_id: str,
        amount: int,
        trace_reference: Optional[Dict[str, Any]] = None,
        provider_status: str = "SUCCEEDED",
        sim_time: int = 0
    ) -> bool:
        """
        Confirms a previously reserved pending platform refund ([0108], [0119], [0127], Claim 14):
        - Moves pending -> confirmed without double counting.
        - Records processor status and optional trace reference (ARN) WITHOUT resolving
          the customer-credit obligation!
        """
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            return False
        acc = self._sync_from_storage(payment_id)
        if not acc:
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

        acc["processor_status"] = provider_status
        if trace_reference is not None:
            acc["trace_reference"] = dict(trace_reference)
        acc["retained_overlap_exposure"] = (
            acc["allocations"]["refund_pending"]
            + acc["allocations"]["processor_refund_confirmed"]
            + acc["policy_counted_issuer_exposure"]
        )
        acc["exposure_revision"] += 1
        acc["allocation_history"].append({
            "action": "CONFIRM_PROCESSOR_REFUND",
            "amount": amount,
            "provider_status": provider_status,
            "trace_reference": trace_reference
        })
        self._persist_account(acc, sim_time=sim_time)
        return True

    def record_issuer_dispute_overlap(
        self,
        payment_id: str,
        dispute_amount: int,
        dispute_id: str = "disp_default",
        sim_time: int = 0
    ) -> bool:
        """
        Records an authenticated dispute notification as dispute evidence and a separately
        typed policy-counted exposure estimate rather than proof of issuer posting ([0107]–[0108], Claim 14).
        """
        if isinstance(dispute_amount, bool) or not isinstance(dispute_amount, int) or dispute_amount <= 0:
            return False
        acc = self._sync_from_storage(payment_id)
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
        self._persist_account(acc, sim_time=sim_time)
        return True

    def verify_and_record_issuer_posting(
        self,
        payment_id: str,
        posting_evidence: Dict[str, Any],
        current_time: int = 0,
        expected_amount: Optional[int] = None,
        expected_credit_effect_id: Optional[str] = None,
        expected_route: Optional[str] = None
    ) -> bool:
        """
        Evaluates optional issuer-posting evidence route (840/841) through the manifest-selected
        registered verifier VERIFIER_ISSUER_POSTING_FINAL, checking cryptographic authentication,
        payment attribution, credit-effect identity/route, amount, currency, EXPLICIT destination_scope
        (never defaulted!), finality == FINAL, and bank settlement temporal closure (Claim 14, [0120], [0128]).
        """
        acc = self._sync_from_storage(payment_id)
        if not acc:
            return False

        # Require explicit destination_scope and credit_effect_id (Fixes I-12, Claim 14)
        if not posting_evidence.get("destination_scope") or not posting_evidence.get("credit_effect_id"):
            return False
        if posting_evidence.get("destination_scope") != acc["destination_scope"]:
            return False
        if expected_credit_effect_id is not None and posting_evidence.get("credit_effect_id") != expected_credit_effect_id:
            return False
        if expected_route is not None and posting_evidence.get("credit_route") != expected_route:
            return False

        raw_amount = posting_evidence.get("amount", 0)
        if isinstance(raw_amount, bool) or not isinstance(raw_amount, int) or raw_amount <= 0:
            return False
        if expected_amount is not None:
            if isinstance(expected_amount, bool) or not isinstance(expected_amount, int) or expected_amount <= 0:
                return False
            target_amount = expected_amount
        else:
            confirmed = acc["allocations"].get("processor_refund_confirmed", 0)
            target_amount = confirmed if confirmed > 0 else acc["max_allowable_credit"]
        if raw_amount < target_amount:
            return False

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
            return False

        acc["customer_credit_obligation_state"] = "RESOLVED"
        acc["exposure_revision"] += 1
        acc["allocation_history"].append({
            "action": "ISSUER_POSTING_VERIFIED_FINAL",
            "credit_effect_id": posting_evidence["credit_effect_id"],
            "amount": posting_evidence["amount"]
        })
        self._persist_account(acc, sim_time=current_time)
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
        subject_scope: Optional[Dict[str, Any]] = None,
        source_sequence: int = 1,
        verification_revision: int = 1,
        sim_time: int = 0
    ) -> Dict[str, Any]:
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
    ) -> Tuple[bool, str]:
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
        sim_time: int = 0
    ) -> Tuple[bool, str]:
        """Enforces transactional admission limits on INCREASED quantity allocations (Claim 14, [0106])."""
        if not self.storage_engine:
            return False, "TRANSACTIONAL_STORAGE_REQUIRED"
        return self.storage_engine.atomic_increase_lot_allocation(
            allocation_id=allocation_id,
            delta_quantity=delta_quantity,
            sim_time=sim_time
        )

    def record_reversal_or_shortfall(self, payment_id: str, reduced_capacity: int, sim_time: int = 0):
        """Handles later evidence correction or reversal below already allocated quantity ([0109])."""
        acc = self._sync_from_storage(payment_id)
        if not acc:
            return
        allocated = acc["allocations"]["refund_pending"] + acc["allocations"]["processor_refund_confirmed"]
        acc["max_allowable_credit"] = max(0, int(reduced_capacity))
        if allocated > acc["max_allowable_credit"]:
            acc["shortfall_conflict"] = True
        acc["exposure_revision"] += 1
        acc["allocation_history"].append({
            "action": "EVIDENCE_REVERSAL_SHORTFALL",
            "new_capacity": reduced_capacity,
            "allocated": allocated
        })
        self._persist_account(acc, sim_time=sim_time)

    def get_summary(self, payment_id: str) -> Optional[Dict[str, Any]]:
        return self._sync_from_storage(payment_id)
