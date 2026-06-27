// Dashboard — overview page driver.
//
// Real-time strategy: WebSocket pushes drive the fast-moving fields
// (TSLA price, account values, m002 position state, system health),
// REST poll handles the rest (allocator status, P&L today, model
// activity, recent trade list) at a slower 5s cadence.
//
// If the WS handshake fails or the server hasn't emitted yet, the REST
// loop fills the gap — so the page degrades gracefully.

const POLL_MS = 5000;
const TRADES_LIMIT = 30;

function $(id) { return document.getElementById(id); }

function fmtUSD(n, opts = {}) {
  if (n === null || n === undefined || isNaN(n)) return "—";
  const sign = opts.signed && n > 0 ? "+" : "";
  return sign + "$" + Number(n).toLocaleString(undefined, {
    minimumFractionDigits: 2, maximumFractionDigits: 2,
  });
}

function fmtPct(n, opts = {}) {
  if (n === null || n === undefined || isNaN(n)) return "—";
  const sign = opts.signed && n > 0 ? "+" : "";
  return sign + Number(n).toFixed(2) + "%";
}

function pnlClass(n) {
  if (n === null || n === undefined || isNaN(n)) return "pnl-zero";
  if (n > 0) return "pnl-pos";
  if (n < 0) return "pnl-neg";
  return "pnl-zero";
}

function setMetric(elId, formatted, klass) {
  const el = $(elId);
  if (!el) return;
  el.textContent = formatted;
  el.className = "dash-metric-val mono " + (klass || "");
}

// ── Top metric strip ──────────────────────────────────────────────
async function refreshTopStrip() {
  try {
    const [allocResp, pnlResp, statResp] = await Promise.all([
      fetch("/api/allocator/status", { cache: "no-store" }).then(r => r.json()),
      fetch("/api/pnl/today",        { cache: "no-store" }).then(r => r.json()),
      fetch("/api/system/status",    { cache: "no-store" }).then(r => r.json()),
    ]);

    setMetric("v-pool",   fmtUSD(allocResp.pool));
    setMetric("v-budget", fmtUSD(allocResp.session_budget));
    setMetric("v-unsettled", fmtUSD(allocResp.unsettled_today));

    if (allocResp.session_budget && allocResp.pool != null) {
      const delta = allocResp.pool - allocResp.session_budget;
      const sub = $("v-pool-sub");
      if (sub) {
        sub.textContent = fmtUSD(delta, { signed: true }) + " vs morning";
        sub.className = "dash-metric-sub mono " + pnlClass(delta);
      }
    }

    const budgetSub = $("v-budget-sub");
    if (budgetSub) budgetSub.textContent = allocResp.session_date || "—";

    const pnl = pnlResp.realized_pnl || 0;
    setMetric("v-pnl-today", fmtUSD(pnl, { signed: true }), pnlClass(pnl));
    const tradesSub = `${pnlResp.trade_count || 0} trades · ${pnlResp.win_count || 0}W ${pnlResp.loss_count || 0}L`;
    const psub = $("v-pnl-today-sub");
    if (psub) psub.textContent = tradesSub;

    // TSLA (from /api/system/status — already streamed)
    const tsla = statResp.tsla_mid;
    const gap = statResp.gap_pct;
    setMetric("v-tsla", tsla != null ? "$" + Number(tsla).toFixed(2) : "—");
    const tslaSub = $("v-tsla-sub");
    if (tslaSub) {
      tslaSub.textContent = gap != null ? fmtPct(gap, { signed: true }) + " gap" : "";
      tslaSub.className = "dash-metric-sub mono " + pnlClass(gap);
    }
  } catch (e) {
    console.error("refreshTopStrip failed", e);
  }
}

// ── Model cards ───────────────────────────────────────────────────
// State for the live elapsed timer (ticks every 1s in-trade).
const _entryEpoch = { m001: 0, m002: 0 };

function _fmtElapsed(sec) {
  if (!sec || sec < 0) return "0:00";
  const m = Math.floor(sec / 60);
  const s = Math.floor(sec % 60);
  return m + ":" + (s < 10 ? "0" + s : s);
}

function _paintModelCard(model, d) {
  if (!d || d.error) return;
  const isM1 = model === "m001";
  const card = $("card-" + (isM1 ? "m001" : "m002"));
  const pill = $((isM1 ? "m1" : "m2") + "-state");
  if (!card || !pill) return;

  // Status pill — three buckets: in-trade, awaiting, done/idle.
  const active = !!(d.position_active || d.in_trade);
  const m1Fired = isM1 ? !!d.entry_fired : false;
  const m2Enabled = !isM1 ? d.enabled !== false : true;

  if (active) {
    pill.textContent = "in trade";
    pill.className = "dash-pill active";
  } else if (isM1 && m1Fired) {
    pill.textContent = "done · 1 trade fired";
    pill.className = "dash-pill done";
  } else if (!isM1 && !m2Enabled) {
    pill.textContent = "halted";
    pill.className = "dash-pill error";
  } else {
    pill.textContent = isM1 ? "armed · awaiting window" : "scanning";
    pill.className = "dash-pill armed";
  }

  // Flip the card chrome based on active state. The CSS handles
  // hide/show of idle-body vs trade-panel via the `.in-trade` class.
  card.classList.toggle("in-trade", active);

  if (!active) {
    card.classList.remove("pnl-pos", "pnl-neg");
    _entryEpoch[model] = 0;
    return;
  }

  // Position fields. m001 stores entry on the scheduler as
  // entry_price/_active_direction; m002 stores entry_premium. Status
  // endpoints normalize to `position` sub-object — prefer that.
  const pos = d.position || {};
  const entry = pos.entry_price ?? d.entry_price ?? d.entry_premium ?? 0;
  const mid   = pos.current_mid ?? d.current_mid ?? 0;
  const pnlD  = pos.pnl ?? null;
  const pnlP  = pos.pnl_pct ?? d.pnl_pct ?? null;
  const osi   = pos.option_pretty || pos.symbol || d.active_osi || "—";
  const dir   = (pos.direction || d.active_direction || "").toUpperCase();
  const ct    = pos.contracts || d.contracts || 0;
  _entryEpoch[model] = pos.elapsed_seconds != null
    ? (Date.now() / 1000 - pos.elapsed_seconds)
    : (d.entry_epoch || _entryEpoch[model] || Date.now() / 1000);

  // P&L hero
  const prefix = isM1 ? "m1" : "m2";
  const dEl = $(prefix + "-pnl-d");
  const pEl = $(prefix + "-pnl-p");
  if (dEl) dEl.textContent = pnlD != null ? fmtUSD(pnlD, { signed: true }) : "—";
  if (pEl) pEl.textContent = pnlP != null ? fmtPct(pnlP, { signed: true }) : "—";

  // Color-code the whole card by sign
  card.classList.toggle("pnl-pos", (pnlD ?? pnlP ?? 0) >= 0);
  card.classList.toggle("pnl-neg", (pnlD ?? pnlP ?? 0) < 0);

  // Meta lines
  const osiEl   = $(prefix + "-osi");
  const dirEl   = $(prefix + "-dir");
  const quoteEl = $(prefix + "-quote");
  if (osiEl)   osiEl.textContent = osi;
  if (dirEl)   dirEl.textContent = dir + (ct ? " · " + ct + "ct" : "");
  if (quoteEl) {
    quoteEl.textContent =
      "entry $" + Number(entry).toFixed(2) +
      " → mid $" + Number(mid).toFixed(2);
  }
  // elapsed gets re-painted every second by the timer loop below.
}

async function refreshModelCards() {
  try {
    const [m1Resp, m2Resp] = await Promise.all([
      fetch("/api/model001/status", { cache: "no-store" }).then(r => r.json()),
      fetch("/api/model002/status", { cache: "no-store" }).then(r => r.json()),
    ]);
    _paintModelCard("m001", m1Resp);
    _paintModelCard("m002", m2Resp);
  } catch (e) {
    console.error("refreshModelCards failed", e);
  }
}

// Elapsed-time ticker — 1Hz repaint of the m{1,2}-elapsed spans while
// the corresponding card is in-trade. Cheap (two textContent writes/sec).
setInterval(function() {
  ["m001", "m002"].forEach(function(model) {
    const card = $("card-" + model);
    if (!card || !card.classList.contains("in-trade")) return;
    const el = $((model === "m001" ? "m1" : "m2") + "-elapsed");
    if (!el) return;
    const start = _entryEpoch[model];
    if (!start) return;
    el.textContent = _fmtElapsed(Date.now() / 1000 - start);
  });
}, 1000);

// ── Recent trades (combined) ──────────────────────────────────────
async function refreshTrades() {
  try {
    const [m1, m2] = await Promise.all([
      fetch(`/api/model/model001/trades?limit=${TRADES_LIMIT}`,
            { cache: "no-store" }).then(r => r.json()).catch(() => ({ trades: [] })),
      fetch(`/api/model/model002/trades?limit=${TRADES_LIMIT}`,
            { cache: "no-store" }).then(r => r.json()).catch(() => ({ trades: [] })),
    ]);
    // `/api/model/{model}/trades` returns a BARE LIST (not {trades:[…]}).
    // Tolerate both shapes so a shape mismatch doesn't silently empty
    // the recent-trades table.
    const m1Trades = Array.isArray(m1) ? m1 : (m1 && m1.trades) || [];
    const m2Trades = Array.isArray(m2) ? m2 : (m2 && m2.trades) || [];
    const all = [
      ...m1Trades.map(t => ({ ...t, _model: "m001" })),
      ...m2Trades.map(t => ({ ...t, _model: "m002" })),
    ];
    all.sort((a, b) => {
      const ta = a.exit_time || a.entry_time || "";
      const tb = b.exit_time || b.entry_time || "";
      return tb.localeCompare(ta);
    });
    const top = all.slice(0, TRADES_LIMIT);

    const tbody = $("trades-tbody");
    if (top.length === 0) {
      tbody.innerHTML = `<tr><td colspan="11" class="dash-trades-empty">no trades yet today</td></tr>`;
      $("trades-count").textContent = "0 trades";
      return;
    }

    tbody.innerHTML = top.map(t => {
      const time = (t.exit_time || t.entry_time || "").slice(11, 19);
      const osi  = t.option_symbol || "—";
      const dir  = t.direction || "";
      const ct   = t.entry_contracts || "—";
      const entry = t.entry_price != null ? "$" + Number(t.entry_price).toFixed(2) : "—";
      const exitP = t.exit_price  != null ? "$" + Number(t.exit_price).toFixed(2) : "—";
      const pnlD = t.pnl_dollar != null ? fmtUSD(t.pnl_dollar, { signed: true }) : "—";
      const pnlP = t.pnl_pct    != null ? fmtPct(t.pnl_pct, { signed: true }) : "—";
      const status = t.status || "—";
      const reason = t.exit_reason || "—";
      const pnlClassD = pnlClass(t.pnl_dollar);
      const tid = t.trade_id || "";
      const model = t._model === "m001" ? "model001" : "model002";
      // F35 fix (2026-05-14 audit): escape trade_id before inlining
      // into the onclick string literal. A trade_id with a single
      // quote (or any HTML special) would break out of the JS literal.
      const _tidEsc = (window.mhEscape || String)(tid);
      const _modelEsc = (window.mhEscape || String)(model);
      const clickAttr = tid
        ? `class="td-row-clickable" onclick="openTradeDetail('${_modelEsc}','${_tidEsc}')"`
        : "";
      return `<tr ${clickAttr}>
        <td>${time}</td>
        <td>${t._model}</td>
        <td>${osi}</td>
        <td>${dir}</td>
        <td class="r">${ct}</td>
        <td class="r">${entry}</td>
        <td class="r">${exitP}</td>
        <td class="r ${pnlClassD}">${pnlD}</td>
        <td class="r ${pnlClassD}">${pnlP}</td>
        <td>${reason}</td>
        <td>${status}</td>
      </tr>`;
    }).join("");

    $("trades-count").textContent = `${all.length} trades (last ${TRADES_LIMIT})`;
  } catch (e) {
    console.error("refreshTrades failed", e);
  }
}

// ── WebSocket fast-path: push-driven updates for live fields ────────
function applyWS(store, eventType) {
  // TSLA price — push-driven, sub-100ms latency vs the 5s REST poll
  if (store.tsla_mid != null) {
    const v = $("v-tsla");
    if (v) v.textContent = "$" + Number(store.tsla_mid).toFixed(2);
  }
  // Account fields from "account" event
  if (eventType === "account" && store.broker_bp != null) {
    const el = $("v-pool");
    if (el && el.textContent === "—") {
      el.textContent = fmtUSD(store.broker_bp);
    }
  }
  // Portfolio value + today's change — server pulls real values from
  // IBKR account summary (NetLiquidation, today_pnl, today_change_pct).
  if (eventType === "account") {
    const pv = $("v-portfolio");
    if (pv && store.total_portfolio_value > 0) {
      pv.textContent = fmtUSD(store.total_portfolio_value);
    }
    const sub = $("v-portfolio-sub");
    if (sub) {
      const pnl = store.total_today_pnl;
      const pct = store.total_today_change_pct;
      if (pnl != null && pct != null) {
        const sign = pnl >= 0 ? "+" : "";
        sub.textContent = `${sign}${fmtUSD(pnl)} · ${sign}${Number(pct).toFixed(2)}%`;
        sub.className = "dash-metric-sub mono " +
          (pnl > 0 ? "pnl-pos" : pnl < 0 ? "pnl-neg" : "pnl-zero");
      }
    }
  }
  // Live model card updates — push-driven so the P&L hero ticks with
  // every quote, not just every 5s REST refresh. Same paint path as
  // refreshModelCards; the model_full events are emitted ~1Hz from the
  // heavy producer loop.
  if (eventType === "model001_full" && store.model001_full) {
    _paintModelCard("m001", store.model001_full);
  }
  if (eventType === "model002_full" && store.model002_full) {
    _paintModelCard("m002", store.model002_full);
  }
}

// ── Driver ────────────────────────────────────────────────────────
async function refreshAll() {
  await Promise.all([
    refreshTopStrip(),
    refreshModelCards(),
    refreshTrades(),
  ]);
}

document.addEventListener("DOMContentLoaded", () => {
  // Hook into the shared WebSocket client if available. Falls back to
  // REST-only if the WS infrastructure isn't loaded.
  if (window.WSClient) {
    window.WSClient.addRenderer(applyWS);
    try { window.WSClient.connect(); } catch (_) {}
  }
  refreshAll();
  setInterval(refreshAll, POLL_MS);
});
