"""
Simulator Ground Truth: External Participants and Physical Reality.
Kept strictly isolated from controller decision logic to prevent oracle leakage.
"""

import hashlib
from typing import Dict, Any, List, Optional

class SimulatorGroundTruth:
    """Tracks physical state of external participants and network conditions."""
    def __init__(self, idempotency_retention_sec: int = 60):
        self.idempotency_retention_sec = int(idempotency_retention_sec)
        # Optional credential gate (Claim 16): once a gateway is bound, effect-bearing participant
        # operations (refund, notification) accept only calls carrying that gateway's participant credential.
        self._gateway_verifier = None
        # Payments: pay_id => { original_amount, currency, refunded_amount, customer_credited_total, disputes }
        self.payments: Dict[str, Dict[str, Any]] = {
            "pay_tx_901": {
                "original_amount": 400,
                "currency": "USD",
                "refunded_amount": 0,
                "customer_credited_total": 0,
                "disputes": []
            }
        }
        # Processor Idempotency Cache: key => { response, expires_at }
        self.processor_idempotency_cache: Dict[str, Dict[str, Any]] = {}

        # Host Ledger: host_id => { version, balance, adjustments }
        self.host_accounts: Dict[str, Dict[str, Any]] = {
            "host_acc_42": {
                "version": 7,
                "balance": 1000,
                "adjustments": []
            }
        }

        # Work Items: ticket_id => { ticket_id, issue_ref, assigned_owner, status }
        self.work_items: Dict[str, Dict[str, Any]] = {}

        # Delivered Notifications: list of { recipient, template, params, delivered_at }
        self.delivered_notifications: List[Dict[str, Any]] = []

    def seed_payment(self, pay_id: str, original_amount: int, currency: str = "USD"):
        self.payments[pay_id] = {
            "original_amount": int(original_amount),
            "currency": currency,
            "refunded_amount": 0,
            "customer_credited_total": 0,
            "disputes": []
        }

    def seed_host_account(self, host_id: str, version: int, balance: int):
        self.host_accounts[host_id] = {
            "version": int(version),
            "balance": int(balance),
            "adjustments": []
        }

    # Processor refund execution (supports participant-enforced acceptance deadline per Claims 9, 11)
    def bind_gateway(self, gateway: Any) -> None:
        """Require the credential-holding gateway's participant credentials on effect-bearing operations."""
        self._gateway_verifier = gateway

    def _require_gateway_credential(self, participant_id: str, credential: Optional[str]) -> None:
        if self._gateway_verifier is not None and not self._gateway_verifier.verify_credential(participant_id, credential):
            raise PermissionError(f"GATEWAY_CREDENTIAL_REQUIRED: direct call to {participant_id} bypasses the credential-holding gateway")

    def processor_execute_refund(
        self,
        pay_id: str,
        idemp_key: str,
        amount: int,
        sim_time: int,
        acceptance_deadline: Optional[int] = None,
        gateway_credential: Optional[str] = None
    ) -> Dict[str, Any]:
        self._require_gateway_credential("processor_pay_v1", gateway_credential)
        pay = self.payments.get(pay_id)
        if not pay:
            return {"status_code": 404, "error": "PAYMENT_NOT_FOUND"}

        if acceptance_deadline is not None and sim_time >= acceptance_deadline:
            return {
                "status_code": 408,
                "error": "PARTICIPANT_ACCEPTANCE_DEADLINE_EXCEEDED",
                "sim_time": sim_time,
                "acceptance_deadline": acceptance_deadline
            }

        cached = self.processor_idempotency_cache.get(idemp_key)
        if cached:
            if sim_time <= cached["expires_at"]:
                # Deduplicated response within retention window
                return {"status_code": 200, "data": cached["response"], "cached": True}
            else:
                # Retention window expired: processor treats as brand-new transaction!
                pass

        # Execute physical credit
        refund_id = f"ref_{hashlib.sha256(f'{pay_id}_{amount}_{sim_time}'.encode()).hexdigest()[:8]}"
        pay["refunded_amount"] += amount
        pay["customer_credited_total"] += amount

        resp = {
            "refund_id": refund_id,
            "payment_id": pay_id,
            "amount": amount,
            "currency": pay["currency"],
            "status": "SUCCEEDED",
            "created_at": sim_time
        }
        # Idempotency window from configured retention horizon
        self.processor_idempotency_cache[idemp_key] = {
            "response": resp,
            "expires_at": sim_time + self.idempotency_retention_sec
        }
        return {"status_code": 200, "data": resp, "cached": False}

    def processor_query_refund(self, idemp_key: str, sim_time: int) -> Dict[str, Any]:
        cached = self.processor_idempotency_cache.get(idemp_key)
        if cached:
            return {"status_code": 200, "data": cached["response"]}
        return {"status_code": 404, "error": "NOT_FOUND"}

    # External bank dispute arrival
    def external_bank_dispute(self, pay_id: str, dispute_id: str, amount: int, sim_time: int) -> Dict[str, Any]:
        pay = self.payments[pay_id]
        pay["disputes"].append({
            "dispute_id": dispute_id,
            "amount": amount,
            "status": "PROVISIONAL_CREDIT",
            "created_at": sim_time
        })
        pay["customer_credited_total"] += amount
        return {
            "event": "charge.dispute.created",
            "dispute_id": dispute_id,
            "payment_id": pay_id,
            "amount": amount,
            "currency": pay["currency"],
            "reason": "fraudulent",
            "status": "NEEDS_RESPONSE",
            "timestamp": sim_time
        }

    # Host ledger updates (Optimistic Concurrency Control; gated when gateway is bound per Claim 16)
    def host_ledger_update(
        self,
        host_id: str,
        if_match_version: int,
        delta: int,
        desc: str,
        sim_time: int,
        gateway_credential: Optional[str] = None
    ) -> Dict[str, Any]:
        self._require_gateway_credential("service_host_ledger_v2", gateway_credential)
        return self._apply_host_ledger_update(host_id, if_match_version, delta, desc, sim_time)

    def external_host_ledger_update(
        self,
        host_id: str,
        if_match_version: int,
        delta: int,
        desc: str,
        sim_time: int
    ) -> Dict[str, Any]:
        """Models an independent external service or operator modifying the host ledger outside the coordinator."""
        return self._apply_host_ledger_update(host_id, if_match_version, delta, desc, sim_time)

    def _apply_host_ledger_update(self, host_id: str, if_match_version: int, delta: int, desc: str, sim_time: int) -> Dict[str, Any]:
        acc = self.host_accounts.get(host_id)
        if not acc:
            return {"status_code": 404, "error": "ACCOUNT_NOT_FOUND"}
        if acc["version"] != if_match_version:
            return {
                "status_code": 412,
                "error": "PRECONDITION_FAILED",
                "current_version": acc["version"],
                "expected_version": if_match_version
            }
        acc["version"] += 1
        acc["balance"] += delta
        acc["adjustments"].append({"version": acc["version"], "delta": delta, "desc": desc, "t": sim_time})
        return {
            "status_code": 200,
            "host_id": host_id,
            "new_version": acc["version"],
            "new_balance": acc["balance"],
            "timestamp": sim_time
        }

    def host_ledger_blind_restore(self, host_id: str, target_version: int, target_balance: int, desc: str, sim_time: int) -> Dict[str, Any]:
        """Conventional unversioned overwrite (clobbers intervening transactions)."""
        acc = self.host_accounts[host_id]
        acc["version"] = target_version
        acc["balance"] = target_balance
        acc["adjustments"].append({"version": target_version, "delta": target_balance - acc["balance"], "desc": desc, "t": sim_time})
        return {"status_code": 200, "host_id": host_id, "new_version": acc["version"], "new_balance": acc["balance"]}

    # Work item creation (gated when gateway is bound per Claim 16)
    def create_work_item(
        self,
        issue_ref: str,
        assigned_owner: str,
        subject_digest: str,
        sim_time: int,
        gateway_credential: Optional[str] = None
    ) -> Dict[str, Any]:
        self._require_gateway_credential("service_work_item_v1", gateway_credential)
        t_id = f"ticket_{len(self.work_items) + 1:03d}"
        self.work_items[t_id] = {
            "ticket_id": t_id,
            "issue_ref": issue_ref,
            "assigned_owner": assigned_owner,
            "subject_digest": subject_digest,
            "status": "OPEN",
            "created_at": sim_time
        }
        return self.work_items[t_id]

    def deliver_notification(self, recipient: str, template: str, params: dict, sim_time: int,
                             gateway_credential: Optional[str] = None) -> Dict[str, Any]:
        self._require_gateway_credential("service_notification_v1", gateway_credential)
        entry = {"recipient": recipient, "template": template, "params": params, "delivered_at": sim_time}
        self.delivered_notifications.append(entry)
        return {"status_code": 200, "delivery_id": f"msg_{len(self.delivered_notifications)}"}
