# Architecture and Interface Contracts

This document formalizes the system architecture, mathematical models, interface contracts, and boundary guarantees of `rollback_control`.

---

## 1. Core Architecture & Component Decoupling

`rollback_control` is architected as an embeddable Python library that remains strictly decoupled from specific databases, queue brokers, payment providers, and web frameworks.

```mermaid
flowchart TD
    subgraph ExecutionPlane["Execution & Boundary Control"]
        G1["Gate 1: Atomic Authorization<br/>• Single-Use Token<br/>• Predicates & Obligations<br/>• Approved Template Schema<br/>• Stable Occurrence Key"]
        OB[("Durable Outbox<br/>Key: (tenant, exec, occ_id)<br/>Guards: (auth, evidence, epoch)")]
        G2["Gate 2: Guarded Dispatch-Claim<br/>• Monotonic Clock Deadline<br/>• Monotonic Revision Fences<br/>• Continuing Obligation Check"]
    end

    subgraph Adapters["Provider Adapters with Declared Manifests"]
        A1["Payment Processor<br/>(Idempotency Window: 60s)"]
        A2["Versioned Ledger<br/>(If-Match Conditional Update)"]
        A3["Work Item Service<br/>(Receipt-Only Ticketing)"]
        A4["Notification Gateway<br/>(Non-Idempotent Wire Dispatch)"]
    end

    G1 --> OB
    OB --> G2
    G2 --> A1 & A2 & A3 & A4
```

---

## 2. Mathematical Formalization & Monotonic Revision Vectors

Let execution instance $E$ be defined by the tuple:
$$E = \langle \tau, \xi, \mathbf{R}, \mathcal{O}, \mathcal{S}, \mathcal{B} \rangle$$
Where:
- $\tau \in \mathcal{T}$: Tenant identifier.
- $\xi \in \Xi$: Unique execution instance identifier.
- $\mathbf{R} = \langle r_{\text{graph}}, r_{\text{auth}}, r_{\text{ev}}, \epsilon_{\text{trust}} \rangle$: Monotonic revision vector, where each component $\in \mathbb{N}_{\ge 1}$ is strictly non-decreasing.
- $\mathcal{O}$: Set of typed obligations $\{o_1, o_2, \dots, o_n\}$.
- $\mathcal{S}$: Set of edge satisfaction links $\{s_1, s_2, \dots, s_m\}$.
- $\mathcal{B}$: Durable outbox table of authorized actions.

### Gate 1: Atomic Authorization Contract
An authorization request is submitted with token $T$, logical occurrence identity $\omega$, participant $P$, operation $\pi$, parameters $\Theta$, and validity mode $\mu$:
$$\text{Gate1}(T, \omega, P, \pi, \Theta, \mu) \rightarrow \text{Success}(\beta) \mid \text{Reject}(\epsilon)$$

**Invariants Enforced by Gate 1:**
1. **Single-Use Token:** If $T_{\text{id}} \in \text{ConsumedTokens}$, reject with `TOKEN_ALREADY_CONSUMED`.
2. **Trust Epoch:** If $T.\epsilon_{\text{trust}} \ne E.\epsilon_{\text{trust}}$, reject with `TRUST_REGISTRY_EPOCH_MISMATCH`.
3. **Obligation Predicate:** If $\pi \in \{\text{send\_completion\_notification}\}$ and $\exists o \in \mathcal{O}$ such that $o.\text{state} \ne \text{RESOLVED}$, reject with `BLOCKED_BY_ORIGINAL_OBLIGATION`.
4. **Anti-Smuggling Template Validation:** If $\pi = \text{notify}$, verify that $\text{keys}(\Theta) \subseteq \text{AllowedFields}(\Theta.\text{template\_id})$. Unapproved fields produce immediate rejection `TEMPLATE_SCHEMA_VIOLATION_UNAPPROVED_FIELD`.
5. **Stable Logical Occurrence Constraint:** The outbox row $\beta$ is registered under primary key $(\tau, \xi, \omega)$. If an entry with key $(\tau, \xi, \omega)$ already exists:
   - If $\text{SHA256}(\text{Canonical}(\Theta)) = \beta.\text{digest}$, return `EXISTING_REUSED` (idempotent restart survival).
   - Otherwise, reject with `BINDING_CONFLICT`.

### Gate 2: Guarded Dispatch-Claim Contract
Before a worker process dispatches an outbox entry $\beta$ to an external participant over the network, Gate 2 must claim the row:
$$\text{Gate2}(\tau, \xi, \omega) \rightarrow \text{Claimed}(\beta) \mid \text{StaleBlocked}(\epsilon)$$

**Invariants Enforced by Gate 2:**
1. **Monotonic Clock Check:** If $t_{\text{now}} \ge \beta.\text{deadline}$, mark row `STALE_BLOCKED` and reject with `DEADLINE_EXPIRED`.
2. **Revision Vector Fence:** If $\beta.\mathbf{R} \ne E.\mathbf{R}$, mark row `STALE_BLOCKED` and reject with `REVISION_GUARD_FAILED`.
3. **Continuing Permission Check:** If $\beta$ is guarded by blocking obligation $o_b$ and $o_b.\text{state} = \text{RESOLVED}$, mark row `STALE_BLOCKED` and reject with `OBLIGATION_STATE_CHANGED_STALE_BLOCKED`.

---

## 3. Retained Obligations & Edge Satisfaction Links

Traditional distributed systems conflate user-facing communication with financial settlement. When a compensation fails, standard systems either abort the workflow (leaving users in the dark) or declare the workflow resolved (smuggling unverified completion).

`rollback_control` introduces **Edge Satisfaction Links**:
- When a conditional inverse fails with `412 Precondition Failed`, the underlying recovery obligation $o_{\text{recovery}}$ is marked `CONFLICT_BLOCKED`.
- A repair work item (e.g. Jira ticket `ticket_001`) assigned to an operations team creates an edge satisfaction link:
  $$s_{\text{status}} = \langle \text{edge} = \text{STATUS\_NOTIFICATION}, \text{satisfied\_by} = \text{ticket\_001}, \text{original\_obligation} = o_{\text{recovery}} \rangle$$
- This link authorizes the dispatch of a constrained *pending investigation notice* under approved template `TPL_HOST_ADJUSTMENT_PENDING_V1`.
- The original obligation $o_{\text{recovery}}$ remains strictly `CONFLICT_BLOCKED` in durable storage, preventing completion notices until an operator resolves the conflict.

---

## 4. Provider Capability Manifests & Revocation Boundaries

Every provider adapter must expose an explicit capability manifest:

```python
API_MANIFESTS = {
    "stripe_like_payment_processor": {
        "supports_idempotency_keys": True,
        "idempotency_retention_sec": 60,
        "supports_authoritative_status_query": True,
        "validity_mode": "PARTICIPANT_GUARDED",
        "enforces_acceptance_deadline": True
    },
    "host_ledger_service": {
        "supports_conditional_write": True,
        "conditional_header": "If-Match",
        "version_field": "resource_version",
        "supports_authoritative_query": True,
        "validity_mode": "PARTICIPANT_GUARDED"
    }
}
```

### The Revocation Boundary
A database outbox and stable occurrence identities do not prove remote exactly-once execution. Once an HTTP request leaves our enforceable boundary:
1. Revocation is impossible if the remote endpoint has already processed the request.
2. In-flight outcomes during timeouts must be recorded as `EFFECT_UNKNOWN` until resolved by authoritative query or webhook callback.
3. The coordinator never generates a fresh identity to retry an `EFFECT_UNKNOWN` outcome.
