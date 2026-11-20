"""
Conserved-Capacity Credit Exposure Ledger.
Satisfies R3 [0110]–[0113], [0117]–[0120], and Claim 14.
"""

from typing import Dict, Any, Optional

class CreditExposureManager:
    """
    Manages conserved allowable credit capacity and retains external issuer
    credit overlap for dispute reconciliation without claiming bank-level prevention.
    """
    def __init__(self):
        self.accounts: Dict[str, Dict[str, Any]] = {}

    def initialize_account(self, payment_id: str, max_allowable_credit: int, currency: str = "USD"):
        self.accounts[payment_id] = {
            "payment_id": payment_id,
            "currency": currency,
            "max_allowable_credit": max_allowable_credit,
            "allocations": {
                "refund_pending": 0,
                "processor_refund_confirmed": 0
            },
            "retained_overlap_exposure": 0
        }

    def allocate_pending_refund(self, payment_id: str, amount: int) -> bool:
        acc = self.accounts.get(payment_id)
        if not acc:
            return False
        current_allocated = acc["allocations"]["refund_pending"] + acc["allocations"]["processor_refund_confirmed"]
        if current_allocated + amount > acc["max_allowable_credit"]:
            return False
        acc["allocations"]["refund_pending"] += amount
        return True

    def confirm_processor_refund(self, payment_id: str, amount: int):
        acc = self.accounts.get(payment_id)
        if not acc:
            return
        # Transition: consume pending allocation into confirmed
        if acc["allocations"]["refund_pending"] >= amount:
            acc["allocations"]["refund_pending"] -= amount
        acc["allocations"]["processor_refund_confirmed"] += amount

    def record_issuer_dispute_overlap(self, payment_id: str, dispute_amount: int):
        acc = self.accounts.get(payment_id)
        if not acc:
            return
        # Total exposure includes confirmed/pending platform refund + independent provisional dispute credit
        total_platform = acc["allocations"]["refund_pending"] + acc["allocations"]["processor_refund_confirmed"]
        acc["retained_overlap_exposure"] = total_platform + dispute_amount

    def get_summary(self, payment_id: str) -> Optional[Dict[str, Any]]:
        return self.accounts.get(payment_id)
