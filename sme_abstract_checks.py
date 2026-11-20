"""Synthetic finite-state counterexamples only; not application/provider tests."""
from itertools import permutations

# A literal minimal implementation of token uniqueness, unchanged revisions,
# and one automatic attempt per outbox row still admits two logical effects.
def token_case(unique_action):
    consumed, outbox, actions = set(), [], set()
    for token in ("T1", "T2"):
        action = "status-occurrence-1"
        if token in consumed or (unique_action and action in actions):
            continue
        consumed.add(token)
        actions.add(action)
        outbox.append((token, action))
    return len(outbox)

# Expiry has no evidence-mutation event, so unchanged revision is insufficient.
# Full remote acceptance validity requires a participant check, not a local check.
def deadline_case(check_dispatch, participant_checks, delay_after_check):
    expiry, auth_time, claim_time = 10, 9, 9
    if check_dispatch and claim_time >= expiry:
        return False
    accept_time = claim_time + delay_after_check
    if participant_checks and accept_time >= expiry:
        return False
    return accept_time >= expiry

assert token_case(False) == 2
assert token_case(True) == 1
assert deadline_case(False, False, 2)
assert deadline_case(True, False, 2)
assert not deadline_case(True, True, 2)
print("SYNTHETIC CHECKS ONLY: 5 assertions passed")
print("Counterexample A: T1/action A -> committed row 1; T2/action A -> committed row 2; each row dispatches once; two effects.")
print("Counterexample B: authorize t=9; locally claim/check t=9; evidence deadline t=10; participant accepts t=11; local checks pass.")
print("Narrow corrections in this model: action-identity uniqueness excludes A; participant acceptance deadline excludes B.")
print("No real participant, production implementation, performance result, or general correctness proof was tested.")
