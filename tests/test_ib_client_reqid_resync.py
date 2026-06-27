"""IBKR Error 103 "Duplicate order id" regression guard.

`_get_ib_client()` must force an explicit `reqIds(-1)` resync after
every (re)connect. ib_insync syncs `client._reqIdSeq` from the
connect-time `nextValidId`, but that value comes back STALE after
rapid reconnects / gateway container recreations — leaving the
order-id sequence too low, so `getReqId()` reissues an id IBKR has
already seen → Error 103, the order is rejected, and a fill can still
land → orphaned position (2026-05-14 incident).

ib_insync is not installed in the local test env, so these tests
inject a fake `ib_insync` module with a fake `IB`.
"""
import sys
import types

import pytest


class _FakeEvent:
    def __iadd__(self, fn):
        return self


class _FakeClient:
    raise_on_reqids = False

    def __init__(self):
        self.reqIds_calls = []

    def reqIds(self, numIds):
        self.reqIds_calls.append(numIds)
        if _FakeClient.raise_on_reqids:
            raise RuntimeError("simulated reqIds failure")


class _FakeIB:
    last = None
    # `fail_connects`: number of initial connect() calls that raise
    # regardless of clientId (simulates a TRANSIENT clientId conflict
    # that frees up after a moment).
    # `zombie_client_ids`: clientIds that are PERSISTENTLY "in use" —
    # connect() on any of these always raises (simulates a gateway
    # zombie the retry must route around with a fresh clientId).
    # Class attrs so they persist across the fresh IB() each retry makes.
    fail_connects = 0
    zombie_client_ids: set = set()
    connect_attempts = 0
    last_client_id = None

    def __init__(self):
        self.connected = False
        self.client = _FakeClient()
        self.errorEvent = _FakeEvent()
        self.sleep_calls = []
        self.events = []
        _FakeIB.last = self

    def connect(self, host, port, clientId, timeout=10):
        _FakeIB.connect_attempts += 1
        if _FakeIB.fail_connects > 0:
            _FakeIB.fail_connects -= 1
            raise TimeoutError(
                "API connection failed: clientId already in use (Error 326)"
            )
        if clientId in _FakeIB.zombie_client_ids:
            raise TimeoutError(
                f"API connection failed: clientId {clientId} already in "
                f"use (Error 326)"
            )
        self.connected = True
        _FakeIB.last_client_id = clientId
        self.events.append("connect")

    def disconnect(self):
        self.connected = False
        self.events.append("disconnect")

    def isConnected(self):
        return self.connected

    def sleep(self, secs):
        self.sleep_calls.append(secs)
        self.events.append("sleep")


@pytest.fixture
def ibc(monkeypatch):
    _FakeClient.raise_on_reqids = False
    _FakeIB.last = None
    _FakeIB.fail_connects = 0
    _FakeIB.zombie_client_ids = set()
    _FakeIB.connect_attempts = 0
    _FakeIB.last_client_id = None
    fake_mod = types.ModuleType("ib_insync")
    fake_mod.IB = _FakeIB
    monkeypatch.setitem(sys.modules, "ib_insync", fake_mod)
    import project003.broker.ib_client as _ibc
    monkeypatch.setattr(_ibc, "_ib_client", None)
    # Make the connect-retry backoff instant so the tests don't sleep.
    monkeypatch.setattr(_ibc.time, "sleep", lambda *_a, **_k: None)
    return _ibc


def test_resyncs_order_ids_after_connect(ibc):
    """Must force reqIds(-1) after connect, then sleep so the fresh
    nextValidId lands before any order is placed."""
    ib = ibc._get_ib_client()
    assert ib.client.reqIds_calls == [-1], (
        f"expected exactly one reqIds(-1) resync, got "
        f"{ib.client.reqIds_calls}"
    )
    # The resync must happen AFTER connect, with a settle delay after it.
    assert ib.events.index("connect") < ib.events.index("sleep")
    assert ib.sleep_calls, "expected an ib.sleep() to let nextValidId land"


def test_resync_failure_is_non_fatal(ibc):
    """If the reqIds resync raises, `_get_ib_client` still returns a
    usable connected client — the connect-time value just stays."""
    _FakeClient.raise_on_reqids = True
    ib = ibc._get_ib_client()
    assert ib is not None
    assert ib.isConnected()


def test_connect_retries_through_clientid_conflict(ibc):
    """A rapid restart can leave the gateway briefly holding the prior
    session's clientId — connect() fails with Error 326. `_get_ib_client`
    must retry with backoff and recover once the clientId frees up."""
    _FakeIB.fail_connects = 2  # first 2 attempts raise, 3rd succeeds
    ib = ibc._get_ib_client()
    assert ib is not None and ib.isConnected(), (
        "expected a connected client after the clientId conflict cleared"
    )
    assert _FakeIB.connect_attempts == 3, (
        f"expected 3 connect attempts (2 fail + 1 ok), got "
        f"{_FakeIB.connect_attempts}"
    )
    # The recovered client must still get its order-id resync.
    assert ib.client.reqIds_calls == [-1]


def test_connect_gives_up_after_max_attempts(ibc):
    """If the clientId conflict never clears, `_get_ib_client` exhausts
    its retries and raises ConnectionError rather than returning a
    half-dead client — the caller (and circuit breaker) can react."""
    _FakeIB.fail_connects = 99  # never recovers
    with pytest.raises(ConnectionError):
        ibc._get_ib_client()
    assert _FakeIB.connect_attempts == ibc._CONNECT_MAX_ATTEMPTS, (
        f"expected exactly {ibc._CONNECT_MAX_ATTEMPTS} attempts, got "
        f"{_FakeIB.connect_attempts}"
    )


def test_connect_falls_back_to_alternate_clientid(ibc):
    """A PERSISTENT zombie: the gateway never frees the primary clientId.
    Retrying the same id forever is futile — `_get_ib_client` must fall
    back to a fresh clientId and connect on that."""
    from project003.config import IBKR_CLIENT_ID_TRADING_PAPER as _PRIMARY
    # The primary trading clientId is permanently "in use".
    _FakeIB.zombie_client_ids = {_PRIMARY}
    ib = ibc._get_ib_client()
    assert ib is not None and ib.isConnected(), (
        "expected a connected client via a fallback clientId"
    )
    assert _FakeIB.last_client_id == _PRIMARY + ibc._CONNECT_CLIENTID_FALLBACK, (
        f"expected fallback clientId "
        f"{_PRIMARY + ibc._CONNECT_CLIENTID_FALLBACK}, connected on "
        f"{_FakeIB.last_client_id}"
    )
    # The fallback connection still gets its order-id resync.
    assert ib.client.reqIds_calls == [-1]
