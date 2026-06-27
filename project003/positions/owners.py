"""Centralised owner identifiers.

Adding a new algo (model003, …) means appending one line here and registering
its scheduler in app.py — no scattered string literals.

Owners that ever fire entries through the allocator OR through any
broker.services path MUST appear in ``KNOWN_OWNERS``. The position
registry refuses to record_open/record_partial_close/record_close for
unknown owners (intentionally fail-closed), and broker.services.execute_exit
calls validate_owner before issuing SELLs. If you register a model in the
allocator but forget to add it here, every real fill becomes an orphan
that cannot be exited — which is exactly the 2026-05-13 incident.
"""
MANUAL = "manual"
MODEL001 = "model001"
MODEL002 = "model002"
# Operator-initiated end-to-end live verification (single contract trades
# via /api/admin/live-test-entry). Same registry constraints as the algos.
LIVE_TEST = "live_test"
# Disaster-stop sells issued from broker_stop_manager on behalf of the
# original owner. Currently the manager passes through the owner string
# of the position being protected; this is reserved so a future
# manager-initiated close (e.g. emergency flatten on disconnect) has a
# valid identity.
BROKER_STOP = "broker_stop"

KNOWN_OWNERS = frozenset({MANUAL, MODEL001, MODEL002, LIVE_TEST, BROKER_STOP})


def validate_owner(owner: str) -> str:
    if owner not in KNOWN_OWNERS:
        raise ValueError(
            f"unknown owner {owner!r}; must be one of {sorted(KNOWN_OWNERS)}"
        )
    return owner
