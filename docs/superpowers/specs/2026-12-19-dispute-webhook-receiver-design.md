# Design: Dispute webhook receiver

**Status:** The engine changes E1 to E5 (section 7) are built. The receiver itself is a draft, waiting for approval.
**Date:** 2026-12-19

## 1. Why

When a customer disputes a payment, the bank tells the payment processor and the processor sends the merchant a notice. Rollback Control can check such a notice and block further refunds, but it has no way to receive one. Until it does, a refund can be allowed while the bank is also paying the customer.

**Goal:** a real Stripe dispute notice blocks further refunds on that payment, without the merchant writing the connection.

**Success means:**

- A genuine notice blocks new refunds and automatic retries on that payment.
- A false, altered or old notice changes nothing.
- The same notice can arrive many times, in any order, with the same result.
- "Received" is answered only after the dispute is saved.

**Not in this version:** other processors, API polling, file import, answering disputes, proof that the bank paid, and reopening refunds after a dispute ends (see section 9).

**Must not happen:** a notice is accepted but lost, or the receiver closes a refund or allows a "Complete" message. A dispute notice is never proof that the bank has paid.

## 2. Approaches

| Approach | For | Against |
|---|---|---|
| **A. Small web component (WSGI) that the merchant hosts (recommended)** | No third-party packages. Runs on its own or inside an existing Python web application. The merchant keeps control of HTTPS and public access | The merchant must host it |
| B. Web server started by the `rollback-control` command | Easiest to try | Python's built-in server is not meant for public traffic, and the desktop package would open a network port |
| C. Ask the Stripe API regularly | No public address needed | Needs a Stripe API key, and refunds stay open until the next check |

A fits the zero-dependency core. C could later be added as a safety net for missed notices.

**Save first, then answer.** The receiver saves the dispute before it replies, in one short database transaction. If that fails it returns an error, and Stripe [tries again for up to three days](https://docs.stripe.com/webhooks). This avoids a separate queue, a background worker and a new table.

## 3. How it works

```text
Stripe --HTTPS--> merchant's proxy --> receiver (WSGI)
                                         1. check Stripe's signature on the raw body
                                         2. read the dispute and find the payment
                                         3. sign it as evidence the engine trusts
                                         4. record_authenticated_dispute_notification()
                                                  |
                                                  v
                                       shared database <-- refund workers
                                                           (Gate 1, Gate 2, retries)
```

| New file in `src/rollback_control/integrations/` | Job |
|---|---|
| `stripe_disputes.py` | Check the signature and turn the event into a `DisputeNotice`. No database or network |
| `dispute_intake.py` | Sign a `DisputeNotice` as evidence and pass it to the engine. Works for any processor |
| `dispute_webhook.py` | `create_app(...)`: the WSGI component, replies and alerts |

## 4. Checking the notice

1. Accept only `POST`, with a body of at most 256 KB (proposed limit).
2. Read the **raw** body. Parsing it first would break the signature check.
3. Compute HMAC-SHA256 of `<t>.<raw body>` and compare it, in constant time, with every `v1` value in `Stripe-Signature`. Ignore other schemes.
4. Accept any configured secret, so that a secret can be replaced without losing notices.
5. Refuse a timestamp more than 300 seconds from the server's clock.
6. Only then parse the JSON. Refuse an event whose `livemode` differs from the configured mode.

## 5. From Stripe to the engine

| Engine value | Source |
|---|---|
| `tenant_id` | Receiver setting. One endpoint and secret per tenant, never taken from the notice |
| `payment_id` | `payment_intent` by default. The merchant can supply a function if it uses other IDs |
| `dispute_id` | Dispute `id` |
| `amount` | Dispute `amount`, a whole number in the smallest currency unit |
| `currency` | Dispute `currency` in capitals (Stripe sends `usd`, the engine uses `USD`) |
| `observed_time` | When the signature was checked. The engine refuses evidence older than 300 seconds, and Stripe may deliver a notice days later |
| `valid_until` | `observed_time` + 300 |
| `observation_sequence` | The payment's current watermark, or 1 if there is none. Read it again and retry once if it is stale |
| `evidence_id` | Hash of tenant, payment, dispute, amount and currency. The engine's default omits the tenant, so two tenants could collide |
| `exec_id` | `dispute-` + the first 32 characters of the payment ID's hash |
| `obligation_id` | `DISPUTE_` + dispute ID, so that two disputes do not overwrite each other |

The payment ID must be **the same one the refund workers use**. Otherwise the notice is saved but blocks nothing. If no account exists for the payment, the receiver saves the dispute and raises a `PAYMENT_NOT_KNOWN` alert.

**Events**

| Event | Action |
|---|---|
| `charge.dispute.created` | Record the dispute. This includes early inquiries (`warning_...` statuses), to be safe |
| `charge.dispute.closed` | Raise an alert for a person to review. Refunds stay blocked |
| Anything else | Reply 200 and ignore |

## 6. Replies

| Result | Reply | Alert |
|---|---|---|
| Saved, or already saved | 200 | Only if the payment is not known |
| Event not needed | 200 | No |
| Missing, wrong or old signature, or wrong mode | 400 | Yes, with a rate limit |
| Wrong method / body too large | 405 / 413 | No |
| Genuine, but the payment or amount cannot be read | 422 | Yes |
| Engine refused it, or the database is unavailable | 503 | Yes |

Stripe repeats every delivery that does not get a 2xx reply, so a genuine notice is never silently dropped. Replies contain no internal details. Logs contain IDs and result codes, never secrets, signatures or the full body.

## 7. Engine changes needed first

A receiver alone is not enough. I tested the current engine with in-memory SQLite. The PostgreSQL / MySQL dispute code uses the same logic, but I only read it and did not run it.

| # | What happened before the change | Why it matters | Change |
|---|---|---|---|
| E1 | Notice arrives before the payment's account exists: it is saved, but a later refund is **allowed** | Early notices do not protect | Creating an account applies disputes already saved |
| E2 | Creating the account again **clears** the dispute block | A restart or repeated setup removes the protection | Same change as E1 |
| E3 | Two disputes of $1.00 and $0.50 count as **$0.50**, not $1.50 | The exposure is too low | Add up all saved disputes for the payment |
| E4 | A repeated notice **reopens** a dispute obligation that was closed | Stripe may send a notice more than once | A repeat of the same dispute, amount and currency changes nothing |
| E5 | Automatic retries check only the refund's own workflow, not the payment's dispute block (found by reading the code) | A dispute saved by the receiver would not stop a retry | Retries also check the payment's block |

Rules for these changes:

- Make each change inside the write transaction on all three engines. No new table or column is needed: `dispute_exposure_estimates` already holds what E1 to E3 need.
- If a dispute's currency differs from the account's, block refunds and raise an alert, but do not add the amounts together.
- Name the tests `*_on_any_engine` and use `_credit_engines()`. Run `tests/live_database_checks.py` by hand afterwards.

## 8. Settings and security

- **Secrets:** `ROLLBACK_CONTROL_STRIPE_WEBHOOK_SECRETS`, separated by commas, from the environment or `.env`. Never in `runtime.json`.
- **Signing key:** set the engine's evidence key explicitly. By default each process creates a random one, so saved evidence could not be checked after a restart.
- **Database:** the one the refund workers use. The receiver refuses to start with in-memory storage, or without a secret or tenant.
- **Clock:** use `MonotonicClockAuthority`, and keep the server's time synchronized.
- **Network:** HTTPS ends at the merchant's proxy, which also limits request rates. The receiver needs no Stripe API key and makes no outgoing calls.

## 9. Open decision

**Who reopens refunds when a dispute ends in the merchant's favour?** The engine has no supported way to do this today: closing the dispute obligation does not lift the payment's block.

| Option | Effect |
|---|---|
| **Keep blocked and alert a person (recommended for this version)** | Safest and smallest. Legitimate refunds on that payment must be made outside Rollback Control |
| Add a reviewed "reopen refunds" action | More useful, but needs its own rules for who may do it and what proof is required |
| Reopen automatically when Stripe reports `won` | Convenient, but it removes protection without a person checking |

This matters most for early inquiries, where a merchant may want to refund the customer to settle the matter.

## 10. Remaining limits

- A refund that has already left cannot be recalled, even if the notice arrives a second later.
- If delivery fails for more than three days, someone must resend the notice from Stripe.
- The receiver trusts Stripe. A signature proves who sent the notice, not that the claim is justified.

## 11. Tests

All tests use made-up secrets and locally signed events. None contact Stripe or a live database in CI.

| Area | Cases |
|---|---|
| Signature | Valid; changed body; wrong secret; old and future timestamps; two `v1` values; only `v0`; missing header |
| Reading | Missing payment; text instead of a number; zero and negative amounts; lowercase currency; test event on a live endpoint |
| Receiver | Every reply in section 6. A failed save must not return 200 |
| Repeats | Same event twice, two events for one dispute, two deliveries at the same moment |
| Engine | E1 to E5 on all three engines, including "account and notice arrive at the same moment" |
| End to end | Refund sent, signed notice posted, then new refund, Gate 2 and retry are all refused. "Complete" stays blocked |

## 12. Order of work

1. E1 to E5 with tests. These are useful without the receiver, for anyone who passes in notices from their own software.
2. `stripe_disputes.py`, then `dispute_intake.py`, then `dispute_webhook.py`.
3. A short setup guide, including a manual check with Stripe's test mode.
4. Update Known Limits in `README.md` and `docs/USER_MANUAL.md`, `docs/REAL_LIFE_SCENARIOS.md`, and slides 15 and 17. Do this only after the check in step 3 passes.

**Left to the builder:** names inside the modules, the alert interface (reuse `TelemetrySink` if it fits) and the exact body and rate limits.

## Sources

- [Stripe: receive events in your webhook endpoint](https://docs.stripe.com/webhooks)
- [Stripe: the Dispute object](https://docs.stripe.com/api/disputes/object)
- [Stripe: types of events](https://docs.stripe.com/api/events/types)
