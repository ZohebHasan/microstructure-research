# End-to-End Test Plan

A multi-month, exhaustive verification of every layer of the system.
If a bug exists anywhere in the codebase, this plan should find it.

---

## Table of contents

1. [Goals + non-goals](#goals)
2. [Test environment setup](#environments)
3. [Instrumentation + observability](#instrumentation)
4. [Phased timeline (Weeks 1–16)](#phases)
5. [Test catalog by subsystem](#catalog)
   1. [Capital allocator](#cat-allocator)
   2. [OMS](#cat-oms)
   3. [Broker layer](#cat-broker)
   4. [Schedulers (model A, model B)](#cat-schedulers)
   5. [Market data + streams](#cat-streams)
   6. [Databases](#cat-databases)
   7. [API endpoints](#cat-api)
   8. [WebSocket](#cat-ws)
   9. [Auth + security](#cat-auth)
   10. [UI / client](#cat-ui)
   11. [Performance + load](#cat-perf)
   12. [Recovery + fault injection](#cat-recovery)
   13. [Operational + deploy](#cat-ops)
   14. [Compliance + audit](#cat-audit)
6. [Test data + fixtures](#fixtures)
7. [Acceptance criteria](#acceptance)
8. [Bug triage process](#triage)

---

<a name="goals"></a>
## 1. Goals + non-goals

### Goals
- Surface every defect in the production code that affects a real trade
- Verify behavior under failure modes that don't happen often in normal
  operation (crashes, partial fills, broker drops, time skew, etc.)
- Establish baseline performance numbers and regression alerts
- Build a regression suite that runs on every deploy

### Non-goals
- Re-validating strategy edge (the backtests already do this)
- Load-testing the broker (we don't control their infra)
- Penetration testing beyond OWASP top-10 categories (no formal red team)

### What counts as a defect
- Wrong P&L on a closed trade (any amount)
- Position lost / abandoned (broker shows a position the scheduler doesn't track)
- Order stuck in a non-terminal state past expected lifetime
- Allocator sizes a trade contrary to documented rules
- UI displays stale or wrong data for >5s
- Any silent failure (no log, no alert, but behavior diverges)
- Any crash that requires manual restart
- Any test that's flaky (passes/fails randomly) — flakes are defects

---

<a name="environments"></a>
## 2. Test environment setup

### Required environments

| Env | Purpose | Broker mode | DB | Data |
|---|---|---|---|---|
| **`local-dev`** | Engineer's machine | Paper / mocked | tmp dir per test | Synthetic |
| **`ci`** | Automated test runs (GitHub Actions) | Mocked (FakeBroker) | tmp | Synthetic |
| **`staging`** | Manual exploratory + chaos | Paper (real broker paper acct) | `runtime/staging_*.db` | Last 30 days replay |
| **`shadow-live`** | Mirror of prod, reads same data, never submits | Real broker live login, **read-only flag** | Snapshot of prod nightly | Live |
| **`prod`** | Real trading | Real broker cash | `runtime/oms_live.db` etc | Live |

### Synthetic fixtures (CI + local-dev)
- `tests/fixtures/options_chain_normal.json` — N strikes, ATM±X, normal spreads
- `tests/fixtures/options_chain_wide.json` — wide spreads (>5% of mid)
- `tests/fixtures/options_chain_thin.json` — bid==0 on most strikes
- `tests/fixtures/underlying_normal_day.csv` — 1-min bars, no surprises
- `tests/fixtures/underlying_halt_day.csv` — halt during session, then resumes
- `tests/fixtures/underlying_gap_up_day.csv` — opens +8%
- `tests/fixtures/underlying_gap_down_day.csv` — opens -8%
- `tests/fixtures/underlying_flash_crash_day.csv` — -5% in 30s, recovers
- `tests/fixtures/account_summary_small.json` — small cash account
- `tests/fixtures/account_summary_mid.json` — at migration threshold
- `tests/fixtures/account_summary_large.json` — post-PDT
- `tests/fixtures/orders_silent_failure.json` — replay of a known incident

### Test runner setup
- Python: `pytest` for unit + integration tests
- Browser: `playwright` for end-to-end UI tests (Chrome, Safari, Firefox)
- Load: `locust` for performance
- Chaos: custom harness in `tests/chaos/` (kill -9, network partition, disk fill)

---

<a name="instrumentation"></a>
## 3. Instrumentation + observability

Before testing starts, ensure:

- [ ] Every state transition in OMS logs at `INFO` level with `trade_id` + state
- [ ] Every allocator entry/exit logs `[ALLOCATOR]` with full context
- [ ] Every broker submission logs latency, fill prices, slippage vs mid
- [ ] Every error logs full traceback (no swallowed exceptions)
- [ ] Every model decision logs `[MODEL] DECISION:` with all input features
- [ ] Every UI page-load logs page name, latency, status
- [ ] Every WebSocket connection logs `[WS] connect/disconnect/error`
- [ ] All logs go to `journalctl -u trading-server`
- [ ] Disk usage of log dir monitored, log rotation configured

Add these structured metrics (Prometheus-style counters/histograms):
- `app_orders_submitted_total{owner, intent}`
- `app_orders_filled_total{owner, intent}`
- `app_orders_rejected_total{owner, intent, reason}`
- `app_pnl_realized_dollars{owner, date}`
- `app_broker_latency_ms{operation}` histogram
- `app_allocator_pool_dollars` gauge
- `app_oms_active_orders` gauge
- `app_ws_clients` gauge
- `app_api_request_duration_seconds{path}` histogram

---

<a name="phases"></a>
## 4. Phased timeline

| Week | Phase | Focus | Exit criteria |
|---|---|---|---|
| 1 | **0. Setup** | Instrumentation in place, fixtures created, CI green | All instrumentation lines emit, fixtures load, `pytest` 100% pass |
| 2–3 | **1. Unit coverage** | Fill gaps in test suite, every public function has tests | Coverage ≥85% on `oms/`, `shared/`, `broker/services.py`, model schedulers |
| 4 | **2. Integration** | Two-component interactions (allocator+OMS, OMS+broker, etc.) | All integration scenarios from §5.2 pass |
| 5–6 | **3. Paper-trading replay** | Re-run historical days end-to-end against staging | Replay reproduces known P&L within 0.5% |
| 7–8 | **4. Chaos** | Kill processes, drop network, fill disk, skew clock | System recovers without data loss per §5.12 |
| 9–10 | **5. Performance + load** | Latency budgets, throughput limits, memory growth | p99 latencies under budget per §5.11 |
| 11 | **6. UI + UX** | Every browser, every breakpoint, every workflow | UI checklist §5.10 100% pass |
| 12 | **7. Security** | OWASP top-10 against API + WS + cookies | No CVSS-≥7 finding |
| 13 | **8. Live shadow** | Run alongside prod, compare outputs | Zero divergence over 5 trading days |
| 14 | **9. Operational** | Deploy, watchdog, backup, restore | All Phase 8/9 of §5.13 pass |
| 15 | **10. Long-tail** | Edge cases, weird inputs | Bug triage queue is empty |
| 16 | **11. Final regression + sign-off** | Re-run full suite, document any remaining known issues | Sign-off doc with risk-accepted items |

Total: **16 weeks** (~4 months). Compressible to 12 weeks if 2 engineers
work in parallel.

---

<a name="catalog"></a>
## 5. Test catalog by subsystem

Each test below has the shape:

> **ID**: `CAT-NNN` — name
> **Severity** if fails: `CRIT` / `HIGH` / `MED` / `LOW`
> **Setup**: how to arrange state
> **Steps**: what to do
> **Expected**: what should happen
> **Verify**: how to check

---

<a name="cat-allocator"></a>
### 5.1 Capital allocator

**ALLOC-001 — session_budget captures morning SettledCash** · CRIT
- Setup: paper mode, starting_paper_pool=$3,000; market closed (pre-open)
- Steps: call `start_session(<date>)`
- Expected: `session_budget()` returns $3,000; `pool()` returns $3,000
- Verify: assertions + log line `[ALLOCATOR] Session started <date>: budget=$3,000.00`

**ALLOC-002 — start_session idempotent within a day** · HIGH
- Setup: post-ALLOC-001
- Steps: call `start_session(<date>)` again, then call with a mutated `_pool`
- Expected: second call is a no-op; budget stays at $3,000 even if pool changed
- Verify: budget unchanged after mutation

**ALLOC-003 — T+1 rollover at next session** · CRIT
- Setup: state after a trade: pool=$2,400, unsettled=$700
- Steps: call `start_session(<next-date>)`
- Expected: pool=$3,100, unsettled=$0, session_budget=$3,100
- Verify: all three values

**ALLOC-004 — Reservation auto-expiry** · HIGH
- Setup: reservation for model A with expires_at = now() - 1s
- Steps: call `available_for("model_b")`
- Expected: reservation is dropped; model B sees full budget
- Verify: `_reservations` dict empty after call

**ALLOC-005 — Reservation→claim conversion** · CRIT
- Setup: model A reserved $900; market data ready
- Steps: `submit_entry(owner="model_a", direction="long", trade_id="t1")`
- Expected: reservation deleted; claim of actual cost ($600) created
- Verify: reservations[A] gone; claims[A] present with $600

**ALLOC-006 — Reservation surplus released** · HIGH
- Setup: A reserves $900; B sees $2,100
- Steps: A fires, uses $600
- Expected: B's available jumps to $2,400 (the $300 surplus freed)
- Verify: `available_for("model_b") == 2400.0`

**ALLOC-007 — available_for math** · HIGH
- Setup: A claim=$600, B reserve=$450
- Steps: query `available_for` for each owner
- Expected: A sees budget - $450 = $2,550; B sees budget - $600 = $2,400
- Verify: both values

**ALLOC-008 — Migration alert at threshold** · MED
- Setup: paper mode with starting_paper_pool above PDT threshold
- Steps: `start_session(today)`
- Expected: `status()["migration_alert"] == True`; CRIT log line emitted
- Verify: status dict + caplog records

**ALLOC-009 — Migration alert OFF below threshold** · MED
- Setup: $3,000 pool
- Steps: `start_session`
- Expected: alert stays False
- Verify: status()

**ALLOC-010 — Insufficient settled cash refusal** · CRIT
- Setup: budget=$3,000, pool manually set to $400, want a 1-contract trade at $600
- Steps: `submit_entry`
- Expected: returns `EntryResult(success=False, error="insufficient_settled_cash")`
- Verify: error field

**ALLOC-011 — Owner profile ceiling clamp** · HIGH
- Setup: A registered at 30%; submit_entry passes `want_pct=0.50`
- Steps: submit_entry
- Expected: ceiling clamps to 30%, sizes 1 contract not 2
- Verify: claimed_dollars == cost for 1ct

**ALLOC-012 — Sum-check oversubscription warning** · MED
- Setup: register two owners summing to >100%
- Steps: register both via `register_owner`
- Expected: CRIT log `[ALLOCATOR] OVERSUBSCRIBED: sum(...) = X% across owners ...`
- Verify: caplog record

**ALLOC-013 — Floor=1 contract when % math underflows** · CRIT
- Setup: B registered at 15% with floor=1; budget=$3,000; premium=$600/ct (15% × $3k = $450 < $600)
- Steps: submit_entry
- Expected: contracts_filled=1, cost=$600 (floor kicks in)
- Verify: result.contracts_filled

**ALLOC-014 — Floor refused when slice can't afford it** · HIGH
- Setup: A reserves $2,500, leaving B $500 available; B floor=1, premium=$600
- Steps: B submit_entry
- Expected: refused with `cant_afford_floor_in_slice`
- Verify: error string

**ALLOC-015 — Floor refused when live cash insufficient** · CRIT
- Setup: pool manually=$500, floor=1, premium=$600
- Steps: submit_entry
- Expected: refused with `insufficient_settled_cash`
- Verify: error

**ALLOC-016 — Concurrent submit_entry thread safety** · HIGH
- Setup: 10 threads simultaneously submit_entry for different (owner, trade_id)
- Steps: launch threads, await all
- Expected: all 10 succeed if capacity exists; claims dict has 10 entries; no exceptions
- Verify: count + state consistency

**ALLOC-017 — Claim reconstruction on init from positions registry** · CRIT
- Setup: positions registry has an A position from before a crash
- Steps: instantiate fresh `CapitalAllocator()`
- Expected: claims dict has A entry matching position
- Verify: claims["model_a"].dollars matches qty * avg_price * 100

**ALLOC-018 — Paper-mode cash mechanics (no intraday compounding)** · CRIT
- Setup: paper mode, budget=$3,000, fire 4 sequential winning trades
- Steps: 4× (submit_entry, submit_exit at $7)
- Expected: each trade's claimed_dollars is the SAME (no compounding); pool ends at $0; unsettled ends at $2,800
- Verify: all 4 r.claimed_dollars equal; final pool() and unsettled()

**ALLOC-019 — Pool grows ONLY on session start (cash-account rule)** · CRIT
- Setup: paper, mid-trading-day; mid-trade pool=$X
- Steps: close a winning trade
- Expected: pool unchanged (doesn't grow with P&L intraday); unsettled grew
- Verify: pool delta == 0

**ALLOC-020 — Live mode pool source is SettledCash, not NetLiq** · CRIT
- Setup: mock broker to return SettledCash=$2,500, NetLiquidation=$3,500
- Steps: instantiate allocator in live mode
- Expected: pool() returns $2,500
- Verify: assertion + check that NetLiq is NOT used

**ALLOC-021 — Unsettled never adds to deployable** · CRIT
- Setup: pool=$1,000, unsettled=$5,000
- Steps: call `available_for(owner)` with no claims
- Expected: returns at most session_budget (NOT pool+unsettled); GFV-safe
- Verify: returned value

**ALLOC-022 — Idempotent register_owner** · MED
- Steps: register A twice with different want_pct
- Expected: second call overwrites the first; no error
- Verify: profile.want_pct == latest value

**ALLOC-023 — Reservation refused when insufficient** · HIGH
- Setup: 0 budget
- Steps: reserve $900
- Expected: returns False
- Verify: return value + reservations dict unchanged

**ALLOC-024 — release_reservation drops it** · MED
- Setup: A has reservation
- Steps: release_reservation("model_a")
- Expected: reservation gone
- Verify: dict

**ALLOC-025 — Stale unsettled cleared on session start** · MED
- Setup: paper, _unsettled=$2,800 from yesterday
- Steps: start_session(today)
- Expected: unsettled rolled into pool (paper) or recomputed from broker (live)
- Verify: unsettled() == 0 after

---

<a name="cat-oms"></a>
### 5.2 OMS (Order Management System)

**OMS-001 — Order created in NEW state on submit** · CRIT
- Steps: `oms.submit(owner, intent=ENTRY, trade_id, osi, side, type, qty, limit_price)`
- Expected: returns Order with state=NEW, order_id starting "ord_"
- Verify: object inspection + DB row exists

**OMS-002 — Valid state machine transitions** · CRIT
- For each allowed transition (NEW→PENDING, PENDING→WORKING, WORKING→PARTIAL, PARTIAL→FILLED, WORKING→CANCELLING, CANCELLING→CANCELLED, etc.):
  - Setup: order in source state
  - Steps: invoke the transition method
  - Expected: state advances, persisted to DB

**OMS-003 — Invalid transitions raise** · CRIT
- Transitions to test as forbidden: FILLED→WORKING, NEW→FILLED (skip), CANCELLED→PARTIAL, etc.
- Expected: each raises `RuntimeError` with "invalid transition"
- Verify: pytest.raises

**OMS-004 — Idempotency: duplicate active submit refused** · CRIT
- Setup: 1st submit creates order in NEW
- Steps: 2nd submit with same (owner, intent, trade_id)
- Expected: 2nd returns Order(REJECTED, error="duplicate_active_order:<order_id>")
- Verify: error string includes 1st order_id

**OMS-005 — Force=True permits replacement** · HIGH
- Setup: 1st submit creates order
- Steps: 2nd submit with same key + `force=True`
- Expected: 2nd succeeds as NEW; 1st is NOT auto-cancelled (caller responsibility)
- Verify: both orders exist

**OMS-006 — Race protection: 2nd exit refused** · CRIT
- Setup: exit submitted, in NEW state
- Steps: 2nd exit for same trade_id
- Expected: refused with `exit_already_in_flight` or `duplicate_active_order`
- Verify: error

**OMS-007 — Entry and exit coexist for same trade_id** · HIGH
- Setup: entry submitted, in WORKING state
- Steps: submit exit for same trade_id
- Expected: succeeds (different intents)
- Verify: both orders active

**OMS-008 — Full fill in one record_fill** · CRIT
- Setup: order qty=2, in WORKING state
- Steps: record_fill(2, $6.00)
- Expected: state=FILLED; filled_qty=2; avg_fill_price=6.00; terminal_at set
- Verify: all fields

**OMS-009 — Partial fills, VWAP avg** · CRIT
- Setup: order qty=4, in WORKING
- Steps: record_fill(1, $6.00), then record_fill(3, $6.20)
- Expected: avg_fill_price == 6.15 (volume-weighted); final state=FILLED
- Verify: math

**OMS-010 — Overfill raises** · HIGH
- Setup: order qty=2, fully filled
- Steps: record_fill(1, $6.00) — past fill
- Expected: raises KeyError (order is terminal, no longer in active map)
- Verify: pytest.raises

**OMS-011 — first_fill_at captured once** · MED
- Setup: record 2 fills
- Steps: check first_fill_at after each
- Expected: set on first fill, NOT overwritten on second
- Verify: timestamp stays

**OMS-012 — Cancel lifecycle** · CRIT
- Setup: order in WORKING
- Steps: mark_cancelling → mark_cancelled
- Expected: state CANCELLING then CANCELLED; terminal_at set
- Verify: state + timestamp

**OMS-013 — Cancel race: filled-before-cancel-confirmed** · HIGH
- Setup: order in CANCELLING
- Steps: record_fill (filled before broker confirmed cancel)
- Expected: state=FILLED (race allowed); terminal_at set
- Verify: state machine accepts CANCELLING→FILLED

**OMS-014 — get_active_orders filters** · MED
- Setup: orders for 2 owners, 2 trade_ids, 2 intents
- Steps: query with each filter combination
- Expected: filter math is correct (AND of all filters)
- Verify: result counts

**OMS-015 — has_active_exit / has_active_stop** · MED
- Setup: exit + stop for trade_id "t1"
- Steps: query both
- Expected: both return True
- Verify: booleans

**OMS-016 — Event bus: every transition emits expected event** · HIGH
- For each transition, assert subscriber receives correct event type
- Verify: OrderSubmittedEvent (on PENDING), OrderFilledEvent (on each fill), OrderTerminalEvent (on terminal)

**OMS-017 — Subscriber exception isolation** · HIGH
- Setup: subscriber A raises, subscriber B records
- Steps: fire an event
- Expected: A's exception logged; B still receives event
- Verify: B's recorded list

**OMS-018 — Persistence: order row exists after submit** · CRIT
- Steps: submit, then read DB directly via SQLite
- Expected: row matches order's fields
- Verify: SQL query

**OMS-019 — Persistence: every state change updates DB** · CRIT
- Setup: order goes NEW→PENDING→WORKING→FILLED
- Steps: snapshot DB after each transition
- Expected: state column matches in-memory state at each step
- Verify: 4 SQL queries

**OMS-020 — Rehydration: active order restored after restart** · CRIT
- Setup: order in WORKING in DB; instance discarded
- Steps: create new OrderManager from same DB
- Expected: `get_active_orders()` returns the order; state=WORKING
- Verify: result + log line `[OMS] Rehydrated N active orders`

**OMS-021 — Rehydration: terminal orders NOT in active map** · CRIT
- Setup: FILLED order in DB
- Steps: rehydrate
- Expected: not in active map; queryable via get(order_id)
- Verify: get_active_orders returns empty, get() returns the order

**OMS-022 — Rehydrated order can continue lifecycle** · HIGH
- Setup: rehydrated WORKING order
- Steps: record_fill on it
- Expected: state advances to FILLED
- Verify: state

**OMS-023 — Multi-thread submit ordering** · HIGH
- Setup: 50 threads submitting concurrent orders for different keys
- Steps: launch, await all
- Expected: all order_ids unique; all orders in DB; no exceptions
- Verify: set(order_ids) length == 50

---

<a name="cat-broker"></a>
### 5.3 Broker layer (`broker/services.py`)

**BRK-001 — execute_entry success path** · CRIT
- Setup: mock broker returning fill within 200ms
- Steps: execute_entry(osi, qty=1, bid, ask, owner, trade_id)
- Expected: returns list[FillResult] with success=True, filled_qty=1
- Verify: list length + fields

**BRK-002 — execute_entry timeout** · HIGH
- Setup: mock broker hanging for >10s
- Steps: execute_entry
- Expected: raises within worker timeout; failure is loud
- Verify: exception type

**BRK-003 — execute_entry rejection** · CRIT
- Setup: mock broker rejecting with a generic rejection error
- Steps: execute_entry
- Expected: returns list with success=False, error field populated
- Verify: error string non-empty

**BRK-004 — execute_exit success** · CRIT
- Same as BRK-001 but for exit

**BRK-005 — execute_exit rejection — known incident root cause** · CRIT
- Setup: mock broker rejecting SELL while a working broker stop exists for same OSI
- Steps: execute_exit
- Expected: rejection is loud (no silent fallback to mid-price)
- Verify: caller sees error and DOESN'T mark trade closed

**BRK-006 — broker_stop_manager.cancel(wait=True) returns when confirmed** · CRIT
- Setup: stop is WORKING at broker
- Steps: cancel(wait=True, timeout_s=0.5)
- Expected: returns True after broker confirms cancellation (within timeout)
- Verify: return value + broker no longer shows stop

**BRK-007 — broker_stop_manager.cancel timeout returns False** · HIGH
- Setup: mock broker not confirming cancel
- Steps: cancel(wait=True, timeout_s=0.5)
- Expected: returns False after 0.5s
- Verify: return + duration measurement

**BRK-008 — pause_broker_stop_for_exit / restore_broker_stop** · CRIT
- Verify: pause sets stop_qty=0, restore puts it back
- Verify: 2 round-trips to broker + state assertions

**BRK-009 — Broker connection drop → reconnect** · HIGH
- Setup: kill broker gateway container mid-session
- Steps: observe app for 60s
- Expected: app detects disconnection within 30s; reconnect attempted; alert logged
- Verify: journalctl + status endpoint

**BRK-010 — get_settled_cash field selection** · CRIT
- Setup: mock broker returning SettledCash, BuyingPower, AvailableFunds, NetLiquidation
- Steps: call get_settled_cash()
- Expected: returns SettledCash (most conservative)
- Verify: == SettledCash value, NOT others

**BRK-011 — get_settled_cash fallback when SettledCash missing** · HIGH
- Setup: mock broker returning only BuyingPower + AvailableFunds (no SettledCash)
- Steps: call
- Expected: falls back to BuyingPower; logs warning
- Verify: result + log

**BRK-012 — Mode swap paper → live** · CRIT
- Setup: paper mode active
- Steps: POST /api/system/mode with {live: true}
- Expected: gateway container restarts; session_budget recaptured from live SettledCash; allocator pool updates
- Verify: status endpoint shows live + new pool

**BRK-013 — Mode swap during active trade refused** · CRIT
- Setup: model in active position
- Steps: try to swap mode
- Expected: refused with 4xx; trade unaffected
- Verify: response code + position intact

**BRK-014 — Gateway watchdog detects hung container** · HIGH
- Setup: pause the broker container (Docker pause)
- Steps: wait 90s
- Expected: gateway_watchdog.sh detects, sends alert, attempts restart
- Verify: journalctl shows watchdog log

**BRK-015 — Concurrent execute_entry calls serialized** · HIGH
- Setup: 5 threads call execute_entry simultaneously
- Steps: launch
- Expected: all marshalled through worker thread; no broker thread-safety errors
- Verify: results + no asyncio TimeoutError in logs

---

<a name="cat-schedulers"></a>
### 5.4 Schedulers (model A + model B)

**SCH-A-001 — Session start at market open ± 5s** · CRIT
- Setup: production env, market about to open
- Steps: observe journalctl around open
- Expected: `[MODEL_A] Session started YYYY-MM-DD ...` log within ±5s of open
- Verify: log timestamp

**SCH-A-002 — Voting logic** · CRIT
- Setup: feed synthetic features that should produce a long signal
- Steps: trigger entry-window evaluation
- Expected: signal fires when voter quorum agrees on direction
- Verify: signal log + voter agreement counts

**SCH-A-003 — Reserve allocation at session start** · CRIT
- Setup: model A starts, allocator initialized
- Expected: `[MODEL_A] Reserved X% of session_budget ($X of $Y) until <time>`
- Verify: allocator.status() shows reservation

**SCH-A-004 — Reservation auto-expires at cutoff** · HIGH
- Setup: model A hasn't fired by cutoff
- Steps: advance clock past cutoff
- Expected: reservation gone; available_for(model_b) jumps
- Verify: status snapshot

**SCH-A-005 — Force-close at intraday cutoff** · CRIT
- Setup: model A in active trade just before cutoff
- Steps: tick clock past cutoff
- Expected: cascade tracker fires force_close; exit submitted
- Verify: trade status closed promptly

**SCH-A-006 — Kill switch (TRADING_HALTED=True)** · CRIT
- Setup: model A about to fire entry; set `config.TRADING_HALTED = True`
- Steps: entry signal arrives
- Expected: entry refused; log `kill switch ACTIVE — entry blocked`
- Verify: no trade fires

**SCH-A-007 — Daily loss limit halt** · CRIT
- Setup: trade log shows today's model A P&L ≤ -10% of starting bp
- Steps: signal fires
- Expected: entry refused with `daily_loss_limit_hit`
- Verify: log + no trade

**SCH-A-008 — Cascade voting exit progression** · CRIT
- Setup: in trade, P&L moves through configured levels
- Steps: feed ticks at each level
- Expected: cascade transitions through states (running → voting → protect/moonshot → exit)
- Verify: state transitions in trade_events DB

**SCH-A-009 — Moonshot threshold** · MED
- Setup: at voting, classifier returns just above vs just below threshold
- Expected: above triggers moonshot mode, below does NOT
- Verify: two test cases

**SCH-A-010 — Restart mid-trade restores via cascade_state JSON** · CRIT
- Setup: model A in active trade, then `systemctl restart trading-server`
- Steps: wait for boot
- Expected: cascade tracker restored; scheduler resumes managing trade; logs `[MODEL_A] Cascade restored / Scheduler reattached`
- Verify: scheduler state + DB position registry consistent

**SCH-B-001 — Session window enforcement** · CRIT
- Setup: model B enabled
- Steps: feed feature ticks at various times around the configured window
- Expected: signals fire only within the allowed window
- Verify: log lines + suppression of out-of-window signals

**SCH-B-002 — Model threshold** · CRIT
- Setup: feature vector that produces probability just below then just above threshold
- Steps: feed both
- Expected: below does NOT fire; above does
- Verify: signal log

**SCH-B-003 — Cascade exit thresholds (t1, t2, stop, trail)** · CRIT
- Setup: in trade
- Test each trigger separately:
  - opt_pct hits target1 → arms trail (no exit yet)
  - opt_pct hits target2 → close
  - opt_pct hits stop → close
  - after target1, opt_pct drops from peak → close (trail)
- Verify: each fires correctly

**SCH-B-004 — Time stop** · HIGH
- Setup: entry at T; tick just before and after time-stop
- Expected: time_out fires at configured horizon
- Verify: exit reason

**SCH-B-005 — EOD force-close** · CRIT
- Setup: model B in trade entered late in session (so time-stop would be past close)
- Steps: tick past EOD cutoff
- Expected: cascade.force_close fires with reason "eod_force_close"
- Verify: exit reason + trade closed before market close

**SCH-B-006 — No new entries after window cutoff** · CRIT
- Setup: signal would fire just after cutoff
- Expected: signal suppressed (out of allowed window)
- Verify: no entry log

**SCH-B-007 — Session window anchored to wall clock** · HIGH
- Setup: server restart mid-session
- Steps: first underlying tick after restart
- Expected: session_open_epoch = today's open (NOT now); session check uses wall clock
- Verify: cutoff still applies correctly

**SCH-B-008 — Reconstruction on restart mid-trade** · CRIT
- Setup: model B in position; positions registry has model B row; in-memory cascade lost (restart)
- Steps: scheduler.start() called
- Expected: `[MODEL_B] RECONSTRUCTION on boot:` log; cascade tracker rebuilt; _position_active=True
- Verify: state + log

**SCH-B-009 — Direction inferred from OSI (call→long, put→short)** · MED
- Setup: positions registry has a put OSI
- Steps: reconstruct
- Expected: _active_direction = "short"
- Verify: state

**SCH-B-010 — Floor=1ct kicks in when % math underflows** · CRIT
- (Already covered by ALLOC-013; verify the model B scheduler exercises this path)

**SCH-B-011 — model B registers with correct profile at start()** · MED
- Steps: scheduler.start()
- Expected: `[ALLOCATOR] Registered model_b: want_pct=X% min_pct=Y% cap=Zct entries/day=N floor=1ct`
- Verify: log

---

<a name="cat-streams"></a>
### 5.5 Market data + streams

**STREAM-001 — L1 quote propagates to wsStore** · HIGH
- Setup: WS client connected
- Steps: broker L1 callback fires with bid/ask
- Expected: `wsStore.mid` updates within 100ms; render fires
- Verify: client wsStore + page DOM

**STREAM-002 — L2 book updates feed model B feature extractor** · CRIT
- Setup: model B in entry window
- Steps: 30 seconds of L2 ticks
- Expected: BookFeatureExtractor accumulates; features stable; signal can fire
- Verify: feature extractor state via debug endpoint

**STREAM-003 — best_long / best_short pre-computed on every underlying tick** · CRIT
- Setup: underlying price changing, option chain quotes available
- Steps: feed 10 underlying ticks across $1 range
- Expected: state["best_long"]["osi_symbol"] tracks ATM call; price ladder updates within 50ms
- Verify: state snapshot per tick

**STREAM-004 — Option chain re-subscribes when ATM moves** · HIGH
- Setup: underlying near a strike; subscribed to ATM±N strikes
- Steps: underlying moves significantly
- Expected: subscription set rotates to track new ATM; old far-OTM subscriptions cancelled
- Verify: broker subscription count + range

**STREAM-005 — Halt detection** · CRIT
- Setup: feed broker HALT message for underlying
- Steps: deliver via L1 callback
- Expected: state["halted"] = True; UI shows HALTED pill; entry refusals propagate
- Verify: state + UI

**STREAM-006 — prev_close fetched within 1s of broker connect** · MED
- Setup: fresh process start, broker just connected
- Steps: wait 1s
- Expected: state["prev_close"] != None
- Verify: state

**STREAM-007 — gap_pct computation** · MED
- Setup: prev_close and current mid known
- Expected: gap_pct computed correctly
- Verify: state["gap_pct"]

**STREAM-008 — Stale data detection (no L2 update >30s)** · CRIT
- Setup: pause broker feed for 60s
- Steps: query /api/system/status
- Expected: l2_healthy=False; UI shows STALE pill in red
- Verify: API + UI

**STREAM-009 — Stream restart on disconnect** · HIGH
- Setup: kill broker connection
- Steps: wait 60s
- Expected: stream auto-reconnects; status returns to live within 90s
- Verify: stream_status field

**STREAM-010 — Option_quote callback latency p99 < 50ms** · MED
- Setup: log timestamp inside callback vs broker's tick timestamp
- Steps: collect 1000 samples
- Expected: p99 callback latency under 50ms (excluding broker latency)
- Verify: histogram

---

<a name="cat-databases"></a>
### 5.6 Databases

**DB-001 — Every DB has WAL mode** · CRIT
- Steps: open each DB, `PRAGMA journal_mode;`
- Expected: returns "wal"
- Verify: across all production DBs (oms_live, trade_log_live, accounting_live, positions_live)

**DB-002 — Schema integrity on boot** · CRIT
- Steps: fresh DB; let init code run
- Expected: every CREATE TABLE / CREATE INDEX statement runs without error
- Verify: introspection (`.schema`)

**DB-003 — Concurrent read/write under WAL** · HIGH
- Setup: 10 threads write, 10 threads read on same DB
- Steps: 60s of concurrent ops
- Expected: no SQLITE_BUSY errors; all writes committed
- Verify: success counts

**DB-004 — Backup script + restore validation** · CRIT
- Setup: take a snapshot via scripts/backup_dbs.sh
- Steps: restore the snapshot, verify row count + sample queries
- Expected: restored DB byte-identical to original (or at least logically equivalent)
- Verify: row counts + spot-check rows

**DB-005 — Disk full handling** · HIGH
- Setup: fill disk to <100MB free
- Steps: attempt to insert into trade_log
- Expected: SQLITE_FULL error surfaces as exception + CRIT alert; no silent corruption
- Verify: alert + no half-rows

**DB-006 — orders table has correct schema** · CRIT
- Steps: introspect `oms_live.db.orders`
- Expected: all columns from `oms/persistence.py` SCHEMA present + indexes
- Verify: column list + index list

**DB-007 — Position registry uniqueness (broker, osi)** · CRIT
- Steps: insert two rows with same broker+osi
- Expected: 2nd insert fails (UNIQUE constraint)
- Verify: IntegrityError

**DB-008 — Migration safety: no data loss** · CRIT
- Steps: take backup, run migrations, compare
- Expected: every row in old DB is present in new DB; no schema-only changes silently dropping data
- Verify: row count by table

---

<a name="cat-api"></a>
### 5.7 API endpoints

**API-001 — Every endpoint returns valid JSON** · HIGH
- Steps: for each registered route, GET (auth'd), assert response.json() doesn't raise
- Verify: parsing + content-type header

**API-002 — Auth gates non-public endpoints** · CRIT
- For each `/api/*` except `/healthz`:
  - Steps: GET without cookie
  - Expected: 401
  - Verify: status code

**API-003 — Rate limit on /login** · HIGH
- Steps: POST /login 20 times in 10s
- Expected: after 5 failures, returns 429
- Verify: status

**API-004 — 2FA enforced on every login** · CRIT
- Steps: complete /login successfully, then GET /dashboard
- Expected: redirected to /login/2fa
- Verify: no /dashboard access without TOTP

**API-005 — Cookie attributes** · HIGH
- Steps: check Set-Cookie header on /login response
- Expected: HttpOnly, Secure, SameSite=Lax (or Strict)
- Verify: header parsing

**API-006 — /api/pnl/today shape** · CRIT
- Steps: GET /api/pnl/today
- Expected: keys realized_pnl, trade_count, win_count, loss_count, win_rate, ...
- Verify: schema validation

**API-007 — /api/pnl/calendar/{y}/{m}** · CRIT
- Steps: GET /api/pnl/calendar/<year>/<month>
- Expected: days[] has correct number of entries for that month
- Verify: count + first/last date

**API-008 — /api/allocator/status** · CRIT
- Steps: GET
- Expected: keys pool, session_budget, unsettled_today, claims, reservations, migration_alert
- Verify: schema

**API-009 — /api/oms not exposed yet (per roadmap)** · LOW
- Steps: GET /api/oms/active
- Expected: 404
- Verify: status

**API-010 — Endpoint p99 latency** · MED
- Setup: bombard each endpoint with 1000 reqs
- Expected: p99 < 100ms for read-only endpoints (excl. broker round-trips)
- Verify: histogram

**API-011 — Invalid input (negative qty, etc.) → 422** · HIGH
- Steps: POST endpoints with junk payloads
- Expected: 422 Unprocessable Entity, structured error
- Verify: response

**API-012 — /api/risk/snapshot returns Greeks when chain has them** · HIGH
- Setup: option_meta cache populated
- Steps: GET
- Expected: positions[].delta/gamma/theta/vega populated for known OSIs
- Verify: non-null fields

**API-013 — /api/system/snapshot includes all subsystems** · MED
- Steps: GET
- Expected: keys allocator, oms, model_a, model_b, streams, mode, process, issues, positions
- Verify: presence of each

**API-014 — /api/pnl/attribution group_by param validation** · MED
- Steps: GET with group_by=bogus
- Expected: returns error dict listing supported values
- Verify: response

---

<a name="cat-ws"></a>
### 5.8 WebSocket

**WS-001 — Connection handshake** · CRIT
- Steps: connect WS to wss://<HOST>/ws with auth cookie
- Expected: receives "hello" event within 1s
- Verify: hello event payload (server_time, mode, supported_events)

**WS-002 — Unauthenticated connection refused** · CRIT
- Steps: connect without cookie
- Expected: closes with 1008 (policy violation)
- Verify: close code

**WS-003 — Quote event delivery** · CRIT
- Setup: connected client
- Steps: trigger underlying price tick
- Expected: receives "quote" event with bid/ask/mid within 200ms
- Verify: timing + payload

**WS-004 — Position event on trade entry** · CRIT
- Setup: connected
- Steps: model B fires entry
- Expected: receives "position" event with active=True, osi, qty
- Verify: event timing relative to entry log

**WS-005 — Reconnect with exponential backoff** · HIGH
- Setup: connected
- Steps: server kills connection
- Expected: client retries with 250ms, 500ms, 1s, 2s, 4s, 8s, 10s caps
- Verify: timing of reconnect attempts

**WS-006 — Diff-filter drops unchanged events** · MED
- Setup: underlying price stable (bid/ask unchanged) for 30 ticks
- Expected: client receives 1 event, not 30
- Verify: event count

**WS-007 — Event ordering preserved** · HIGH
- Setup: 100 rapid quote events on server
- Expected: client receives in same order
- Verify: timestamps strictly increasing

**WS-008 — Slow client doesn't block other clients** · HIGH
- Setup: 2 clients; pause one (no recv)
- Expected: 2nd client continues receiving; 1st client's queue eventually overflows + disconnects
- Verify: 2nd client tick latency

---

<a name="cat-auth"></a>
### 5.9 Auth + security

**SEC-001 — Password hashing (bcrypt or stronger)** · CRIT
- Steps: check `/login` source for plaintext compare
- Expected: hashed compare via stable algorithm
- Verify: code review

**SEC-002 — Session cookie HttpOnly + Secure** · CRIT
- (covered by API-005)

**SEC-003 — CSRF protection on POST endpoints** · CRIT
- Steps: POST a state-changing endpoint from cross-origin
- Expected: refused (CSRF token missing or origin mismatch)
- Verify: response

**SEC-004 — XSS in stored fields** · CRIT
- Steps: insert `<script>alert(1)</script>` into a trade-comment / alert field
- Expected: HTML escaped on render; no script execution
- Verify: rendered DOM

**SEC-005 — SQL injection via query params** · CRIT
- Steps: GET `/api/model/<name>/trade/'OR'1'='1`
- Expected: parameterized query; no SQL exec
- Verify: response 404 or 400, not 500

**SEC-006 — Rate limit on login (covered by API-003)**

**SEC-007 — 2FA secret stored encrypted at rest** · CRIT
- Steps: read auth state file
- Expected: TOTP secret encrypted or hashed
- Verify: file content

**SEC-008 — Session fixation prevention** · HIGH
- Steps: get a session cookie, then login
- Expected: session ID rotates on login
- Verify: cookie value before vs after

**SEC-009 — Logout invalidates session** · HIGH
- Steps: logout, then GET /dashboard with same cookie
- Expected: 401, redirect to /login
- Verify: status

**SEC-010 — Public paths allowlist accuracy** · CRIT
- Steps: GET each path NOT in `_PUBLIC_PATHS`
- Expected: 401 if not authenticated
- For each path in `_PUBLIC_PATHS`: 200 without auth
- Verify: both directions

**SEC-011 — File traversal in /static** · CRIT
- Steps: GET `/static/../../etc/passwd`
- Expected: 404 or 403
- Verify: response

**SEC-012 — TLS cert validity** · CRIT
- Steps: openssl s_client to example.com
- Expected: valid cert chain, not expiring within 30 days
- Verify: cert details

**SEC-013 — HSTS header** · MED
- Steps: GET /
- Expected: Strict-Transport-Security header present
- Verify: response headers

**SEC-014 — Force-entry endpoint requires 2FA-fresh session** · HIGH
- Steps: stale session calls a privileged endpoint
- Expected: refused; reauth required
- Verify: response

---

<a name="cat-ui"></a>
### 5.10 UI / client

**UI-001 — Every page renders without JS console errors** · CRIT
- Pages: /, /dashboard, /accounting, /risk, /attribution, /system, /model_a, /model_b, /status, /issues
- For each: open in browser, check console
- Expected: zero errors, zero red warnings
- Verify: playwright collect console messages

**UI-002 — Theme consistency across pages** · HIGH
- For each page: take screenshot at 1920×1080
- Expected: card backgrounds match design tokens; borders match; same font; same spacing
- Verify: visual diff or color sampling

**UI-003 — Form controls render consistently** · HIGH
- Take screenshots of select dropdowns
- Expected: boxed style (NOT hairline underline)
- Verify: visual

**UI-004 — Responsive breakpoints** · MED
- For each page, render at: 1920, 1440, 1280, 1024, 768, 480
- Expected: layout adapts (grid columns collapse); no horizontal scroll
- Verify: playwright screenshots

**UI-005 — Browser compat** · HIGH
- Each page tested in: Chrome (latest), Safari (latest), Firefox (latest), Edge (latest)
- Expected: rendering identical
- Verify: visual comparison

**UI-006 — Dashboard auto-refresh** · CRIT
- Setup: dashboard open, no trades yet
- Steps: wait 5s
- Expected: price ticks (WS) and pool number stays current
- Verify: DOM mutation observer

**UI-007 — Trade-detail modal opens on row click** · HIGH
- Setup: dashboard with trades
- Steps: click any trade row
- Expected: modal opens, charts render, events listed
- Verify: modal DOM + chart presence

**UI-008 — Calendar heat map clickable for days with trades** · MED
- /accounting: click a green day
- Expected: day modal opens with trades for that date
- Verify: modal content

**UI-009 — Empty states render gracefully** · MED
- Setup: no trades yet today
- Verify: "no trades yet today" placeholder shown, NOT a JS error or blank screen

**UI-010 — Loading states shown for slow operations** · MED
- Setup: mock /api/pnl/calendar to delay 3s
- Steps: navigate to /accounting
- Expected: skeleton or "loading..." placeholder shown during fetch
- Verify: DOM during loading

**UI-011 — Issues banner appears on CRIT alerts** · CRIT
- Setup: trigger a CRIT issue (e.g., disable broker)
- Expected: red banner with CRIT severity appears within 5s
- Verify: banner DOM

**UI-012 — Migration-alert banner at threshold** · MED
- Setup: starting_paper_pool above PDT threshold
- Steps: visit /dashboard
- Expected: orange/red banner showing migration alert
- Verify: banner content

**UI-013 — WebSocket reconnect indicator** · MED
- Setup: connected
- Steps: kill server briefly
- Expected: WS pill flips to "reconnecting" / red; reconnects when server back
- Verify: pill state

**UI-014 — Keyboard shortcuts** · LOW
- Each page: test Tab navigation, Escape to close modal
- Expected: focusable elements reachable; modal closes on Escape
- Verify: focus state

**UI-015 — Accessibility (ARIA roles, contrast)** · MED
- Run axe-core scan on each page
- Expected: zero WCAG AA violations on color contrast; alert/banner have role="alert"
- Verify: axe report

---

<a name="cat-perf"></a>
### 5.11 Performance + load

**PERF-001 — Allocator.submit_entry p99 < 5ms (paper mode)** · MED
- Setup: paper mode, no broker
- Steps: 10,000 submit_entry calls
- Expected: p99 < 5ms
- Verify: histogram

**PERF-002 — OMS.submit p99 < 2ms** · MED
- Steps: 10,000 submits
- Expected: p99 < 2ms (in-memory + DB insert)
- Verify: histogram

**PERF-003 — DB insert sustained rate** · MED
- Steps: insert 1000 orders, then 1000 fills, in WAL mode
- Expected: completes in <5s (200 inserts/sec)
- Verify: timing

**PERF-004 — API endpoint p99 (auth'd) < 100ms** · MED
- Tools: locust hammering /api/* endpoints
- Expected: read endpoints p99 < 100ms
- Verify: report

**PERF-005 — Page load time p99 < 2s** · MED
- Setup: cold cache, 4G simulated network
- Verify: lighthouse

**PERF-006 — Memory growth over 24h** · HIGH
- Setup: continuous trading sim
- Expected: RSS stable; grows < 10% over 24h
- Verify: ps + free hourly

**PERF-007 — CPU during market hours** · MED
- Setup: live trading session
- Expected: avg <30% CPU, p99 <70%
- Verify: top sampling

**PERF-008 — WS push latency** · HIGH
- Setup: connected client, server emits event
- Steps: timestamp emit vs client receive
- Expected: p99 < 100ms
- Verify: histogram

**PERF-009 — Concurrent client count** · MED
- Setup: connect 20 WS clients
- Expected: server handles, all receive events; no degradation
- Verify: per-client latency

---

<a name="cat-recovery"></a>
### 5.12 Recovery + fault injection

**REC-001 — kill -9 mid-trade** · CRIT
- Setup: model B in active position
- Steps: SIGKILL the trading-server process
- Expected: systemd restarts; on boot, position registry intact; model B reconstruction kicks in; cascade resumes
- Verify: position closes via EOD or cascade trigger after restart

**REC-002 — Server reboot during market hours** · CRIT
- Setup: mid-session, model A in trade
- Steps: `reboot`
- Expected: trading-server starts on boot; cascade_state JSON restores tracker; position survives
- Verify: same as REC-001

**REC-003 — Broker Gateway container kill** · CRIT
- Setup: in trade
- Steps: `docker kill broker-gateway`
- Expected: app detects disconnect; alert raised; position still in registry; on reconnect, position reconciliation
- Verify: alert + position intact after Gateway resumes

**REC-004 — Network partition: app ↔ broker** · HIGH
- Setup: iptables block to broker Gateway port
- Steps: hold for 90s, then unblock
- Expected: reconnection logic kicks in; if reconnect within 2 min, no data loss
- Verify: stream resumes; position state intact

**REC-005 — Disk full during trade** · CRIT
- Setup: in trade; fill disk to 99%
- Steps: trigger an exit
- Expected: DB write fails loudly; alert + CRIT log; in-memory state still tracks position; manual intervention path documented
- Verify: alert + recovery procedure

**REC-006 — Out of memory** · HIGH
- Setup: OOM killer kicks process
- Steps: simulate
- Expected: systemd restarts; full recovery
- Verify: same as REC-001

**REC-007 — Clock skew** · HIGH
- Setup: NTP off; system clock drifts by 5 min
- Steps: observe entry/exit timing
- Expected: alert raised on clock drift > 30s; positions not affected (broker provides own timestamps)
- Verify: alert

**REC-008 — Time zone change (DST transition)** · MED
- Setup: simulate DST spring-forward day
- Expected: market open still triggers session start correctly; intraday cutoff still maps to correct wall-clock time
- Verify: log timestamps + behavior

**REC-009 — Database corruption** · HIGH
- Setup: corrupt a DB file with random bytes
- Steps: restart server
- Expected: CRIT alert on boot; refuses to start with corrupted state; manual restore path
- Verify: refusal + alert

**REC-010 — Mid-trade deploy** · HIGH
- Setup: model B in trade
- Steps: bash deploy/server-deploy.sh
- Expected: restart picks up new code; trade survives via reconstruction
- Verify: trade state pre vs post deploy

**REC-011 — Partial fill mid-exit** · CRIT
- Setup: exit submitted for qty=4; broker fills 2 only
- Steps: process partial fill
- Expected: claim adjusted to remaining 2 contracts; position registry updated; subsequent exit can complete the close
- Verify: claim.contracts == 2 + retry path

**REC-012 — OMS DB rehydration accuracy** · CRIT
- Setup: OMS has 3 WORKING orders, 50 FILLED orders
- Steps: discard OrderManager, rebuild from DB
- Expected: 3 active orders rehydrated; 50 stay terminal in DB only
- Verify: get_active_orders count + DB query

**REC-013 — Allocator claim reconstruction from registry** · CRIT
- Setup: positions registry has 1 model A + 1 model B open
- Steps: create fresh allocator
- Expected: claims dict has both, with correct dollars per position
- Verify: claims dict

---

<a name="cat-ops"></a>
### 5.13 Operational + deploy

**OPS-001 — Deploy without downtime gap** · HIGH
- Steps: deploy mid-day (paper mode!)
- Expected: gap < 5s; existing trades survive
- Verify: trade state continuous

**OPS-002 — systemd auto-restart on crash** · CRIT
- Steps: kill -9 the python process
- Expected: systemd restarts within 10s
- Verify: process timestamp

**OPS-003 — Gateway watchdog** · HIGH
- Setup: docker pause broker-gateway
- Steps: wait 90s
- Expected: watchdog detects via crontab; restarts container; alert
- Verify: container resumes

**OPS-004 — Crontab fires on schedule** · MED
- Verify each cron entry: backup, dataset upload, watchdog
- Expected: timestamps in log files within ±1 min of scheduled time

**OPS-005 — Backup contains all DBs** · CRIT
- Steps: run scripts/backup_dbs.sh
- Expected: tarball includes all production DBs
- Verify: tar -tf

**OPS-006 — Backup retention** · MED
- Setup: backups dir
- Expected: only N most-recent backups kept (per script); old ones rotated
- Verify: ls timing

**OPS-007 — Log rotation** · MED
- Setup: journalctl + app.log
- Expected: logs rotate before filling disk
- Verify: log size over time

**OPS-008 — Alert delivery (Slack, email, page)** · CRIT
- Steps: trigger a CRIT alert
- Expected: notification arrives within 30s
- Verify: receipt

**OPS-009 — Mode swap not allowed during active trade** · CRIT
- (covered by BRK-013)

**OPS-010 — Holiday handling (no trading on market holidays)** · MED
- Setup: simulate a market holiday
- Expected: schedulers don't fire; no expected-no-data alerts
- Verify: holiday calendar honored

**OPS-011 — Half-day handling (early close)** · MED
- Setup: half-day flag
- Expected: model B EOD force-close adjusts to early close instead of regular close
- Verify: scheduler behavior

**OPS-012 — Weekly broker token rotation** · CRIT
- Setup: deliberately let the weekly token expire
- Expected: app detects on next boot; sends reauth banner + requires manual 2FA
- Verify: banner + reconnect flow

---

<a name="cat-audit"></a>
### 5.14 Compliance + audit

**AUD-001 — Every order has a complete OMS trail** · CRIT
- Steps: pick 100 random trade_ids; query oms_live.db
- Expected: every order in NEW→PENDING→WORKING→FILLED transitioned through proper states with timestamps
- Verify: row inspection

**AUD-002 — Every trade has fill records** · CRIT
- Steps: pick 100 trade_ids from model_trades
- Expected: every closed trade has ≥1 entry fill + ≥1 exit fill in model_fills
- Verify: JOIN query

**AUD-003 — Daily P&L matches trade-by-trade sum** · CRIT
- For each day in the last 30:
  - Steps: sum pnl_dollar from model_trades WHERE date=X
  - Compare to /api/pnl/date/X
- Expected: exact match
- Verify: SQL vs API

**AUD-004 — Allocator pool delta matches realized P&L (next-session)** · CRIT
- Steps: pool at session-open day N vs day N+1
- Expected: delta ≈ realized P&L from day N (within $10 for fees not counted)
- Verify: reconciliation report

**AUD-005 — No ghost positions** · CRIT
- Steps: cross-check broker positions vs positions registry
- Expected: zero discrepancies
- Verify: orphan-scan endpoint returns []

**AUD-006 — TradeRecorder events match OMS events** · HIGH
- Steps: pick 50 trade_ids; query trade_events vs OMS orders for same trade
- Expected: every entry_fill event has a corresponding OMS FILLED order
- Verify: JOIN

**AUD-007 — Audit log immutability** · CRIT
- Steps: attempt to UPDATE or DELETE from trade_events or orders table
- Expected: SHOULD NOT be possible from app code (only INSERT)
- Verify: code review; SQL check

**AUD-008 — Time stamps in canonical timezone** · MED
- Steps: sample 100 timestamps from each table
- Expected: all in ISO 8601 with timezone (ET) or epoch
- Verify: format check

---

<a name="fixtures"></a>
## 6. Test data + fixtures

### Synthetic chains

Each fixture is a JSON file with the shape:
```json
{
  "underlying": "<SYMBOL>",
  "spot": 435.20,
  "expiration": "<YYYY-MM-DD>",
  "strikes": [
    {
      "osi": "<OSI_SYMBOL>",
      "type": "C",
      "strike": 432.5,
      "bid": 5.10, "ask": 5.20, "mid": 5.15,
      "delta": 0.47, "gamma": 0.012, "theta": -0.85, "iv": 0.42
    }
  ]
}
```

Fixtures to build:
- `chain_normal.json` — N strikes (ATM ±X), normal spreads (2-5% of mid)
- `chain_wide.json` — spreads >10% (illiquid)
- `chain_thin.json` — many strikes with bid=0
- `chain_zero_vol.json` — IV crushed near zero
- `chain_high_iv.json` — IV spike (event day)

### Synthetic tick streams

CSV format:
```
timestamp_epoch,bid,ask,last,total_volume
1747142400.0,435.15,435.20,435.18,2500
```

Days to build:
- Normal trend day (slow uptrend)
- Normal range day (no edge)
- Flash crash (sudden -5% drop, recover)
- Gap-up open (+8% before open)
- Gap-down open (-8%)
- Halt day (halt mid-session for 15 min)
- High-volume day (3× normal)
- Low-volume day (0.3× normal)

### Replay harness

`tests/replay/run.py` script that:
1. Takes a date as input
2. Loads chain + tick fixtures for that date
3. Drives the model A + model B scheduler through a full session
4. Compares output P&L to expected value (from historical backtest)
5. Asserts within tolerance

---

<a name="acceptance"></a>
## 7. Acceptance criteria

### Per-phase exit criteria

Each phase requires:
1. All test cases for that phase have PASSED
2. No CRIT bugs open
3. ≤2 HIGH bugs open (with workarounds documented)
4. Test results doc updated with timestamps + sign-off

### Final sign-off (end of Week 16)

The system is ready for production trust if:
- [ ] All CRIT tests pass (100%)
- [ ] All HIGH tests pass (≥95%)
- [ ] No silent failures in any phase
- [ ] Replay matches backtest within 1% P&L over 30 days
- [ ] Shadow-live matches prod within 0.5% over 5 days
- [ ] Memory stable over 24h (≤10% growth)
- [ ] All performance budgets met
- [ ] Documentation updated (design docs, this doc, runbooks)
- [ ] Bug bash held with 2+ engineers, no new CRIT bugs surface
- [ ] Owner has personally verified UI on every page

---

<a name="triage"></a>
## 8. Bug triage process

### Severity definitions
- **CRIT**: data loss, wrong P&L, position abandoned, security breach, complete outage
- **HIGH**: incorrect behavior in normal operation, performance breach
- **MED**: UI bug, minor incorrect calculation that doesn't affect trading
- **LOW**: cosmetic, typos, missing labels

### Lifecycle
1. **Found** — engineer records in a bugs log with test ID + repro
2. **Triaged** — severity assigned + owner
3. **Fixed** — branch with fix + test that reproduces + fix verification
4. **Verified** — re-run the test in clean environment, pass
5. **Closed** — merged + bug log updated

### Stop-the-line rules
- **CRIT in CRIT subsystem (allocator, OMS, broker)** → halt other phases, fix immediately
- **HIGH that affects multiple tests** → root-cause before continuing
- **Three flaky tests in a row** → halt, fix flakiness before testing more

### Weekly review
- Weekly meeting: review bug queue, plan next week's tests, adjust priorities
- Document any "won't fix" decisions with rationale

---

## Maintenance

This document is the source of truth for testing. When a new feature
ships, add tests to the appropriate subsystem section (or create a new
one). Tests are first-class deliverables — code without a test in here
isn't really shipped.
