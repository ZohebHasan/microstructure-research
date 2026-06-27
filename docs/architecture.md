# Architecture

This document describes how the production engine is put together — the
runtime, the state machines, the allocator, the OMS, the crash-recovery
story, and the test harness. The intent is to give a reader enough detail
to evaluate the engineering, not to teach trading.

The companion docs are `docs/data.md` (feed and dataset shape),
`LATENCY.md` (where the wall is for a retail stack), and
`LESSONS_LEARNED.md` (what we got wrong and how we caught it).

Source paths in this doc point at `project003/` — the production engine
package. Models live under `project003/models/`; the durable infrastructure
(allocator, OMS, broker layer, registry, mode swap, harness) is everything
else.

---

## 1. Overview

```
                           ┌──────────────────────────────────────┐
                           │            IBKR TWS Gateway          │
                           │   (Docker, port 4001 cash / 4002     │
                           │    paper, single clientId per app)   │
                           └──────────────────────┬───────────────┘
                                                  │ TWS API
                                                  ▼
 ┌─────────────────┐  L2 book      ┌─────────────────────────────────┐
 │ Polygon (hist)  │──────────────▶│  data/l2_stream.py              │
 │ Databento (L2)  │               │  data/market_stream.py          │
 │ EODHD (chain)   │  L1 quotes    │  data/options_chain.py          │
 └─────────────────┘  trades       │  (ib_insync event loop, own    │
                                   │   thread; callback registry)    │
                                   └──────────┬──────────────────────┘
                                              │ on_book / on_tick /
                                              │ on_trade / on_option_tick
                                              ▼
                       ┌──────────────────────────────────────────────┐
                       │  Trackers (pure compute, per-tick)           │
                       │   microprice_tracker, ofi_calculator,        │
                       │   kyle_lambda_tracker, vpin_calculator,      │
                       │   spread_tracker, book_slope_tracker,        │
                       │   trade_sign_autocorr_tracker, vwap,         │
                       │   atr, bollinger, donchian, hurst, pivot,    │
                       │   realized_vol, cross_asset_tracker, ...     │
                       └──────────┬───────────────────────────────────┘
                                  │ feature vector
                                  ▼
                       ┌─────────────────────────────────┐
                       │  StrategyModel(s)               │
                       │   models/base.py                │
                       │   models/manual/                │
                       │   (model00x lives here when     │
                       │    a model is deployed; the     │
                       │    base class is the contract)  │
                       └──────────┬──────────────────────┘
                                  │ submit_entry / submit_exit
                                  ▼
                       ┌─────────────────────────────────┐
                       │  CapitalAllocator               │
                       │   allocator/coordinator.py      │
                       │   (multi-owner sizing,          │
                       │    session_budget, halt gates)  │
                       └──────────┬──────────────────────┘
                                  │ approved intent
                                  ▼
                       ┌─────────────────────────────────┐
                       │  OrderManager (OMS)             │
                       │   oms/manager.py                │
                       │   (single-flight exits,         │
                       │    idempotent by trade_id,      │
                       │    state machine per order)     │
                       └──────────┬──────────────────────┘
                                  │ negotiated order
                                  ▼
                       ┌─────────────────────────────────┐
                       │  Broker layer                   │
                       │   broker/negotiation.py         │
                       │   broker/option_orders.py       │
                       │   broker/ib_call.py             │
                       │   broker/circuit_breaker.py     │
                       └──────────┬──────────────────────┘
                                  │ TWS reqId / orderId
                                  ▼
                                 (back up to gateway)

                       Side rails (run forever):
                         services/periodic_reconcile.py
                         services/orphan_scanner.py
                         services/mode_swap.py
                         services/panic.py
                         services/halt.py
                         positions/registry.py  (SQLite, single source of truth)
                         ws_producers.py        (WebSocket bus → UI)
```

Three things to notice:

1. The data side and the trading side are decoupled. Trackers are pure
   compute; they don't know about models. Models don't talk to the broker
   directly — they go through the allocator and the OMS.
2. The allocator + OMS + broker layer is model-agnostic. Adding a new model
   is "subclass `StrategyModel`, register with the allocator." Nothing in the
   execution path changes.
3. Crash recovery, reconcile, mode swap, and halt switches are orthogonal
   to strategy logic. They live in `services/` and run as their own threads.

---

## 2. Process model

The engine is a single Python process — a FastAPI app (`project003/app.py`)
serving REST + WebSocket and hosting several background threads. There is
no microservice split; the components above are in-process and communicate
through Python objects, locks, and a registry-backed event bus.

Threads, in roughly start-up order:

| Thread                         | Owner                           | Cadence            |
|--------------------------------|---------------------------------|--------------------|
| L2 stream event loop           | `data/l2_stream.py`             | tick-driven        |
| L1 / market_stream callbacks   | `data/market_stream.py`         | tick-driven        |
| Strategy model main loop(s)    | `models/base.py` `.start()`     | per-tick / timer   |
| EOD watchdog (one per model)   | `models/base.py` `_start_eod_…` | wall-clock         |
| Periodic reconcile             | `services/periodic_reconcile.py`| every N seconds    |
| Orphan scanner                 | `services/orphan_scanner.py`    | every N seconds    |
| L2 recovery / staleness check  | `services/l2_recovery.py`       | every N seconds    |
| WebSocket producer bus         | `ws_producers.py`               | tick + heartbeat   |
| Background workers             | `services/snapshots.py`, etc.   | timer-driven       |
| Mode swap orchestrator         | `services/mode_swap.py`         | on-demand          |

The L2 / IBKR side runs `ib_insync`'s own asyncio loop in a dedicated
thread; everything else uses plain `threading`. The model main loop is
not async — it's a normal Python loop driven by callbacks on the market
stream. We deliberately avoided async-everywhere because the broker layer
has to interleave with synchronous TWS API calls anyway, and the win from
asyncio in a single-ticker system is tiny compared to the debuggability
cost.

State that must survive a restart lives in SQLite under `runtime/`:

```
runtime/
├── positions.db           # active position registry
├── accounting_paper.db    # trade history (paper)
├── accounting_live.db     # trade history (cash)
├── alerts.jsonl           # alert log
├── mode_state.json        # paper ↔ cash toggle persistence
└── ...                    # cached snapshots, session_budget anchors
```

Volatile state (book features, EMAs, regime classifier) is rebuilt from
the L2 stream after restart. We do not persist tick-level state; the trade
state machine and the position registry are the only things we need to
survive a `SIGKILL`.

---

## 3. StrategyModel state machine

Every model — manual desk, model001, model002, future model00N — is a
subclass of `StrategyModel` (`project003/models/base.py`). The base class
owns the state machine, the lock, the allocator round-trip, and the boot
reconstruction. The subclass owns the entry decision and any model-specific
exit logic.

```
                            ┌───────────────────────────────────────┐
                            │                                       │
                            ▼                                       │
                       ┌──────────┐                                 │
       boot ─────────▶ │  CLOSED  │ ◀──────────────── exit fill ────┤
                       └────┬─────┘                                 │
                            │                                       │
                            │ submit_entry()                        │
                            │ allocator approves                    │
                            ▼                                       │
                       ┌──────────┐                                 │
                       │  INTENT  │ ── allocator/broker refuses ──▶─┘
                       └────┬─────┘                                 │
                            │ broker confirms fill                  │
                            ▼                                       │
                       ┌──────────┐                                 │
                       │   OPEN   │ ── partial fail back to OPEN ───┤
                       └────┬─────┘                                 │
                            │ submit_exit()                         │
                            │ (target / stop / trail / EOD)         │
                            ▼                                       │
                       ┌──────────────┐                             │
                       │ PENDING_SELL │                             │
                       └────┬─────────┘                             │
                            │ broker confirms flat                  │
                            └───────────────────────────────────────┘
```

The four states and what they mean:

- **CLOSED** — idle. No position, no claim against the allocator, no
  pending order. The default after a clean exit and after boot.
- **INTENT** — entry submitted, not yet confirmed. The transition
  `CLOSED → INTENT` is atomic under `self._lock`. The allocator's daily
  claim is reserved here, before the broker call goes out. This is what
  prevents two threads firing the same trade twice.
- **OPEN** — broker confirmed fill. Cascade exit watcher is running.
  The position registry has a row keyed by `(owner, broker, osi_symbol)`.
- **PENDING_SELL** — exit submitted, not yet confirmed flat. We do not
  send a second exit while in this state; the OMS single-flight job
  enforces that on its side too, but the state machine is the first gate.

### Where the lock is held

`StrategyModel._lock` (a `threading.RLock`) covers every state transition.
The pattern is:

```python
with self._lock:
    if self._state is not ModelState.CLOSED:
        return self._refuse_entry(signal, "wrong_state")
    self._state = ModelState.INTENT
# broker call happens OUTSIDE the lock
```

We deliberately release the lock before the broker call. Holding the lock
across a network round-trip would block `on_book_update`, which is fed
from the L2 thread, and starve the tracker pipeline. The state machine
makes this safe: once we're `INTENT`, no other path can also be `INTENT`,
so the broker call is uncontested.

### Race conditions handled

The interesting races are:

1. **EOD watchdog vs cascade target hit.** The watchdog runs on a wall
   clock; the cascade fires on a price tick. Both call `submit_exit`.
   The lock + state machine + OMS single-flight ensure only one exit goes
   out — the second caller sees `PENDING_SELL` and bails.
2. **Boot reconstruction vs first live tick.** On boot, we read the
   registry, set state to `OPEN`, and *then* start the L2 stream. A tick
   that arrives mid-reconstruction is dropped by `_tick_preamble` because
   the model isn't `started` yet.
3. **Allocator refusal mid-INTENT.** If the broker rejects the order,
   `_handle_arm_failure` rolls `INTENT → CLOSED` and calls
   `_refund_entry` to release the allocator claim. Failing to release
   here is how you end up with a model that can never trade again
   ("daily cap exhausted" but no trade on the books).

### Boot reconstruction

`StrategyModel.reconstruct_on_boot()` is the crash-recovery contract:

1. Query `positions/registry.py` for open rows owned by `self.owner`.
2. For each open row, call `_adopt_position(row, source="boot")`:
   - Set `_state = ModelState.OPEN`.
   - Restore `active_osi`, `entry_price`, `contracts`, `opened_at`.
   - Resume the cascade exit watcher (model-specific subclass hook).
3. Start the EOD watchdog with the original `force_exit_min`.

The contract is: a `SIGKILL` mid-trade, followed by restart, leaves the
process in the same observable state as before the kill, except the
volatile L2 features are warming back up. The cascade watcher resumes
against the current bid/ask, not the stale snapshot.

---

## 4. CapitalAllocator

`project003/allocator/coordinator.py`. One allocator per process; every
model goes through it. The allocator is the *only* thing that decides
"how many contracts can I send right now," and the *only* thing that
holds the cash claim for an in-flight order.

### Owners

Models register at boot:

```python
allocator.register_owner(
    owner="model002",
    want_pct=0.50,           # target share of pool
    min_pct=0.10,            # floor share (always entitled to this)
    contracts_cap=20,        # hard cap per trade
    min_contracts_floor=1,   # never below this if we trade at all
    expected_daily_entries=1,
)
```

`want_pct` and `min_pct` together let multiple models share a pool without
either starving the other. If model002 has consumed its `want_pct` for
the session, model001 still has its `min_pct` floor.

### session_budget

The allocator anchors a `session_budget` to today's ET date. This is the
"opening BP for sizing purposes" — the dollar pool we draw against. It is
maintained idempotently on every tick:

- If today's anchor doesn't exist, snap it from the current IBKR
  account summary.
- If it exists, reuse it (a mid-day restart doesn't re-snap and double-count
  the morning's realized P&L into the sizing pool).

`session_budget` is intentionally distinct from `available_for(owner)`.
The former is a per-day anchor; the latter is `(session_budget × want_pct)
- already_claimed_today - in_flight_reservations`.

### Reservations

`allocator.reserve(owner, dollars, ttl_s)` claims cash for an in-flight
order. If the broker call hangs or the order is rejected, the reservation
expires (or is explicitly released by `_refund_entry`). This is what
prevents a stuck-INTENT trade from blocking new entries forever.

### Halt gates

Every `submit_entry` checks `halt.is_halted(owner)` before approving.
The operator can `POST /api/system/halt` to kill an owner without
restarting. `services/panic.py` is the same pattern at "everything"
scope: flatten all open positions and halt all owners.

### Why the allocator owns sizing

Sizing used to live in each model. We moved it because:

- Two models could race to claim the same dollars.
- A bug in one model's sizing math could starve the other.
- Daily caps were enforced per-model, so a misbehaving model could blow
  through the pool.
- The IBKR account summary was being queried from multiple places, with
  different staleness assumptions.

After the move, the allocator is the only thing that talks to
`broker/account.py` for BP/cash, and the only thing that decides
"this many contracts." Each model just says "I want to enter long" and
the allocator answers with a recommendation or a refusal.

---

## 5. OMS + broker negotiation

`project003/oms/`. The OMS is the layer between "the model wants to
trade" and "the broker layer makes a TWS call." It owns:

- Per-order state machine (separate from the model state machine; see
  `oms/order.py` for `OrderState`).
- Single-flight async exits (described below).
- Idempotency by deterministic `trade_id`.
- Persistence in SQLite (`oms/persistence.py`, `oms/schema.sql`).
- Subscriber bus for downstream UI updates.

### Single-flight async exit

When the cascade decides "exit now," the model calls `submit_exit(...)`.
The flow:

1. Model transitions `OPEN → PENDING_SELL` under its lock.
2. OMS allocates a job id, returns it to the caller, and runs the exit
   on a worker thread.
3. Worker calls `broker/negotiation.py` to negotiate the limit price
   (start at near-touch, walk it across the spread).
4. If the limit doesn't fill within ~10s, fall back to market.
5. On fill, OMS records `record_fill`, transitions the order to FILLED,
   and notifies the model, which transitions `PENDING_SELL → CLOSED`.

Caller polls `/api/oms/status?job_id=...` to see one of `idle / running /
done / error`. The same path is used by EOD watchdog, operator force-exit,
the cascade target/stop/trail, and the harness `inject_mid` driver.

The "single-flight" part: if a second exit is requested for the same
`trade_id` while one is in flight, the OMS returns the existing job
instead of starting a new one. This is how the EOD watchdog and a
target-hit cascade can fire simultaneously without double-selling.

### Idempotency by trade_id

Every entry gets a deterministic `trade_id`:

```
{owner}-{session_date}-{monotonic_counter}
```

The OMS de-dupes by `trade_id`. If a TWS callback is lost and we retry
the order, the OMS sees the same `trade_id` and returns the existing
order rather than placing a second one. This survived multiple
real-world disconnects in 2026Q1 paper testing.

### Broker layer

`project003/broker/` is the only place that calls TWS:

- `ib_client.py` — connection lifecycle, clientId reuse, reqId tracking.
- `ib_call.py` — wrapper that enforces the circuit breaker and timeout.
- `negotiation.py` — limit-chase with market fallback.
- `option_orders.py` — option-specific order construction.
- `circuit_breaker.py` — 3 consecutive failures → 30s open.
- `order_invariant.py` — sanity checks (qty > 0, side matches OSI right,
  price in spread, etc.) — last line of defense before the TWS call.

While the circuit breaker is open, every broker call raises
`CircuitBreakerOpen`. The allocator catches it on `submit_entry` and
refuses cleanly — `INTENT → CLOSED` with refund — so a flapping gateway
doesn't accumulate stuck states.

---

## 6. Position registry

`project003/positions/registry.py`. SQLite at `runtime/positions.db`.
Single source of truth for "who owns what." Schema:

```sql
CREATE TABLE positions (
  owner          TEXT NOT NULL,    -- "model001" / "model002" / "manual"
  broker         TEXT NOT NULL,    -- "ibkr"
  osi_symbol     TEXT NOT NULL,    -- e.g. "TSLA  260627C00200000"
  contracts      INTEGER NOT NULL,
  entry_price    REAL NOT NULL,
  opened_at      TEXT NOT NULL,    -- ISO timestamp
  trade_id       TEXT,
  meta_json      TEXT,             -- subclass-specific blob
  ...
  PRIMARY KEY (owner, broker, osi_symbol)
);
```

The primary key is `(owner, broker, osi_symbol)` so two owners can hold
the same OSI without colliding (rare in practice, but the harness's
`m1+m2 same-OSI contention` scenario exercises this).

### Boot sequence

`project003/app.py` startup:

1. `init_db()` — open SQLite, ensure schema.
2. `allocator.initialize(paper_mode=...)` — load owners, reconstruct claims
   from the registry (so the day's already-claimed cash is restored).
3. For each `StrategyModel`, call `reconstruct_on_boot()`:
   - Read open rows from the registry for this owner.
   - Adopt each row into in-memory state (state, OSI, price, contracts).
   - Resume the cascade watcher.
4. Start L2 stream + market_stream.
5. Start side-rail threads (reconcile, orphan scanner, WS bus).

This is why a `SIGKILL` mid-trade is recoverable: the registry has every
fact we need to rebuild the state machine, and the live L2 stream gives
us the current bid/ask to resume the cascade against.

---

## 7. Periodic reconcile

`project003/services/periodic_reconcile.py`. A background thread that
periodically asks IBKR for the current position list and compares it to
the registry. Three categories of divergence are surfaced:

| Category               | Meaning                                       | Action                          |
|------------------------|-----------------------------------------------|---------------------------------|
| Registry has, IBKR doesn't | We think we own something we don't        | Alert; may indicate ghost row   |
| IBKR has, registry doesn't | Broker holds something we don't claim     | Orphan alert; route to scanner  |
| Mismatched contract count  | Partial fill we never recorded            | Alert; investigate              |

The orphan case is the one we care about most. It catches the rare
post-fill desync where IBKR confirmed a fill but our process didn't
receive the callback. Before this thread existed, that path produced
real orphan orders during a 2026-05-14 incident — the system now traps
it before it becomes a position.

`services/orphan_scanner.py` is a related rail focused specifically on
finding broker-side positions with no owner in the registry. Manual
adoption (operator assigns it to an owner) or close (flatten it) goes
through the same UI.

---

## 8. Halt switches + circuit breaker

Two layers of "stop trading":

**Per-owner halt** — `services/halt.py` + allocator. Operator hits
`POST /api/system/halt?owner=model002` and that owner is gated at the
allocator. Existing positions are not touched; new entries are refused.

**Circuit breaker** — `broker/circuit_breaker.py`. Counts consecutive
broker-call failures. At 3 fails, the breaker opens for 30s. While open,
every `ib_call` raises `CircuitBreakerOpen`. The allocator catches this
on `submit_entry` and refuses with a clean rollback.

**Panic** — `services/panic.py`. Operator hits `POST /api/system/panic`.
For every open position in the registry: submit a market exit through
the OMS. For every owner: halt. This is the "something is very wrong"
big red button.

The three layers stack: a panic flatten will halt every owner; a halt
won't touch the circuit breaker; an open circuit breaker stops new
entries but a panic flatten still goes through (panic uses market
orders, which bypass negotiation; the breaker still applies, but a
single transient market-order fail won't keep the breaker open against
a panic).

---

## 9. Mode swap orchestrator

The hard part of an IBKR system is the paper ↔ cash gateway swap.
TWS Gateway listens on a different port for each mode (4001 cash /
4002 paper) and a single clientId can only be connected to one
gateway at a time. A naive implementation is: kill the process,
swap the docker container, restart the process. We do it without
a process restart.

`services/mode_swap.py` runs the swap as a 7-phase orchestrator:

```
Phase 1 — quiesce
  • stop L2 stream (drains in-flight ticks)
  • unregister market_stream callbacks
  • pause strategy main loops (they finish their current iteration)
  • snapshot positions registry (for the post-swap reconcile)

Phase 2 — tear down volatile state
  • clear book features, EMAs, regime classifier
  • clear session_budget cache (will re-snap from new gateway)
  • clear NBBO + greeks cache
  • flush WS producers' position view

Phase 3 — gateway swap
  • run scripts/swap_ibgateway.sh <mode>
  • that script stops the current container, starts the other
  • wait for the new gateway to accept TCP on the target port

Phase 4 — connection handshake
  • new ib_client with the target port and reused clientId
  • wait for nextValidId callback (the TWS "I'm ready" signal)
  • timeout after N seconds → roll back

Phase 5 — rewire
  • rebuild L2Stream against the new connection
  • rebuild market_stream callback registry
  • rebuild AlgoEngine / model main loops
  • re-register all trackers

Phase 6 — re-snap
  • new account summary from the new gateway
  • fresh NBBO and greeks
  • re-anchor session_budget against new opening BP (if a new session
    boundary was crossed during the swap, this is the new day)

Phase 7 — verify + announce
  • periodic_reconcile fires once immediately and verifies the
    registry against the new gateway's position list
  • WS bus pushes "mode swap complete" to UI
  • mode_state.json updated to persist the new mode across restarts
```

The race conditions we caught during this work:

- A callback firing into a half-rebuilt market_stream during Phase 5
  (fixed by ordering Phase 5 strictly: build everything, then re-wire,
  not the other way around).
- The position registry left mid-state during the swap because Phase 1
  didn't wait for the model main loop to finish its current iteration
  (fixed by adding an explicit "quiescent" signal in the model's loop).
- The allocator initialized against the wrong `paper_mode` flag because
  the swap updated `mode_state.json` before the allocator re-read it
  (fixed by making the allocator re-initialize as part of Phase 6, after
  the gateway is confirmed up).

`services/mode_state.py` persists the current mode so a restart picks up
the right gateway port without operator intervention.

---

## 10. Test harness

`project003/test_harness/`. HTTP-driven. The harness exposes endpoints
that let an operator (or a scenario script) drive the engine
deterministically:

- `POST /test/force-entry` — hand-fire an entry for a given owner.
- `POST /test/force-exit` — hand-fire an exit.
- `POST /test/inject-mid` — push a synthetic option mid into the cascade.
  This is how we drive the state machine through target / trail / floor
  states without waiting for the market to do it.
- `POST /test/disconnect` — sever the IBKR connection.
- `POST /test/restart` — full process restart with registry preserved.

### Scenarios

`project003/test_harness/scenarios.py` defines ~20 pre-built scenarios.
Grouped by purpose:

```
F1-F10  Fault injection — deliberately try to break the system
  F1   buy_limit_too_low_entry_timeout
  F2   sell_limit_too_high_exit_timeout
  ...
  F10  long_put_bearish_full_cycle

S1-S10  Safety — exercise real production failure modes
  S1   stop_loss_fires_minus_15pct
  S2   eod_watchdog_force_close
  S3   restart_recovery_mid_cascade
  S4   disconnect_mid_cascade
  S5   wall_clock_override_eod
  S6   m1_m2_same_osi_contention
  ...
  S10  long_put_full_cycle

R1-R4  Refactor regression — invariants that must hold after a refactor
  R1   state_machine_walk_m002
  R1b  state_machine_walk_m001
  R2   registry_restart_recovery
  R3   m1_m2_parity
  R4   test_mode_suppresses_auto_only
```

`run_harness_suite.py` runs the whole suite end-to-end. We treat a
green run as the gate for shipping a refactor of any of: the state
machine, the allocator, the OMS, the registry, or the broker layer.

The reason these are HTTP scenarios rather than unit tests: every one
of them exercises the *real* engine, with the real threads running,
the real registry, the real OMS — only the broker and the option ticks
are synthesized. That's what catches the cross-thread bugs that unit
tests miss.

---

## 11. WebSocket bus

`project003/ws_producers.py` and `project003/ws.py`. The UI subscribes
over WebSocket; producers push:

- Position updates (entry, partial fill, exit, P&L).
- Market context (NBBO, mid, regime).
- Allocator state (`session_budget`, claimed, available per owner).
- Alerts and reconcile diffs.
- Mode swap progress.

We migrated from SSE to WebSocket in `feca81d` (commit log) primarily
for backpressure: SSE has no upstream channel, so a slow client would
back up the producer thread and stall the UI. With WebSocket, the
producer can detect a slow consumer and drop stale frames (the latest
position state is always more important than the previous one).

---

## 12. Database surface

Everything stateful is SQLite under `runtime/`. The choice of SQLite,
not Postgres or Redis, is deliberate:

- Single-writer model. The engine is one process; concurrent writers
  aren't a real workload.
- Zero ops. No external service to keep up.
- Crash-safe out of the box (WAL mode).
- Easy backup (copy the file).

The schemas live next to the modules that own them:

- `oms/schema.sql` — orders.
- `positions/registry.py` (`_init_schema`) — positions.
- `broker/accounting.py` — trade history (entries, exits, P&L, fees).

`runtime/` is gitignored. `runtime/positions.db` is the single
source of truth for active positions; everything else is derived
or historical.

---

## 13. Why this layout

A short answer to "why does it look like this":

- **Each model is a self-contained `StrategyModel`.** Adding `model005`
  means subclassing `models/base.py`, registering with the allocator,
  and implementing the subclass hooks (`_on_book_update`, the cascade
  exit decision, the boot adoption hook). Nothing in the execution
  path changes.
- **The allocator + OMS + broker layer is model-agnostic.** The same
  code paths serve the manual desk, the now-archived production models,
  and any future model. The "production-grade" parts are reusable; the
  experimental parts (the strategies themselves) are throwaway.
- **The L2 stream and trackers are agnostic to which model consumes
  them.** A tracker computes microprice; it doesn't know whether
  model001 or model002 is reading it. Adding a tracker is purely
  additive.
- **Mode swap and crash recovery are orthogonal to strategy logic.**
  Neither lives in the model subclass. Neither has to be re-implemented
  for a new model. We treat these as platform features.
- **Tests are layered.** Unit tests cover state-machine transitions and
  allocator math. Integration tests run through a broker mock + a
  recorded market_stream. Chaos tests run the full harness with fault
  injection. The same engine runs in all three; only the inputs change.

The honest case for the layout: this codebase has been refactored
several times as we learned what was load-bearing. The current shape
is what's left after we deleted the parts that didn't earn their
complexity. The state machine started as boolean flags. The allocator
started as a constant. The reconcile thread started as a one-off
script. Each one became its own module when a bug — a real,
production-or-paper bug — taught us that the previous design
couldn't express the invariant we needed.

The models we shipped are mostly retired; see `LESSONS_LEARNED.md`
for why. The engine they ran on is the durable artifact.
