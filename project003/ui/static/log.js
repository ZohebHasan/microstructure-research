// ── Trade Log Page ──
let currentDept = "all";
let allTrades = [];
let _autoOpenedLatest = false;

function setDept(dept) {
  currentDept = dept;
  document.querySelectorAll(".acct-tab").forEach(t => t.classList.remove("active"));
  const tab = document.getElementById(`tab-${dept}`);
  if (tab) tab.classList.add("active");
  renderFiltered();
}

async function refreshAll() {
  try {
    // Only model 001 has an active desk now (manual is dismantled — the
    // /api/model/manual/trades endpoint is gone). Single source of truth
    // is trade_log.db filtered to model='model001'.
    const [summaryRes, m001Res, dailyRes] = await Promise.all([
      fetch("/api/accounting/summary"),
      fetch("/api/model/model001/trades?limit=200"),
      fetch("/api/accounting/daily?days=30"),
    ]);
    const summary = await summaryRes.json();
    const m001Data = await m001Res.json();
    const daily = await dailyRes.json();

    allTrades = [];

    // Model 001 trades
    for (const t of (m001Data.trades || m001Data || [])) {
      allTrades.push({
        source: "model001",
        trade_id: t.trade_id || t.id || "",
        direction: t.direction || "",
        symbol: t.option_symbol || t.symbol || "",
        pnl: Number(t.pnl_dollar || t.pnl || 0),
        pnl_pct: Number(t.pnl_pct || 0),
        entry_price: Number(t.entry_price || 0),
        exit_price: Number(t.exit_price || 0),
        contracts: t.contracts || t.entry_contracts || 0,
        entry_time: t.entry_time || t.timestamp || "",
        exit_reason: t.exit_reason || "",
        paper: true,
        raw: t,
      });
    }

    // Dedupe by trade_id (preserves first occurrence, which keeps the
    // source-of-record: manual rows from accounting, algo rows from model001).
    const seen = new Set();
    allTrades = allTrades.filter(t => {
      const key = t.trade_id;
      if (!key) return true;  // keep entries with no id, just in case
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    });

    // Sort by entry_time descending
    allTrades.sort((a, b) => (b.entry_time || "").localeCompare(a.entry_time || ""));

    // Update capital from SSE balances
    updateCapital();

    renderFiltered();
    renderDailyChart(daily.daily || []);

    // Auto-open the most recent trade once on initial load so trade
    // info is visible by default. Don't override the user's selection
    // on subsequent refreshes.
    if (!_autoOpenedLatest && allTrades.length > 0) {
      _autoOpenedLatest = true;
      const latest = allTrades[0];
      if (latest && latest.trade_id) {
        showDetail(latest.trade_id, latest.source);
      }
    }
  } catch (e) {
    console.error("Refresh failed:", e);
  }
}

function updateCapital() {
  // T1.5: /api/stream was removed (the SSE legacy fallback). Pull the
  // same balances from the per-mode allocator status endpoint that
  // ws.js already drives the rest of the dashboard from.
  fetch("/api/allocator/status").then(r => r.json()).then(s => {
    const used = (s.claims && s.claims.model001 && s.claims.model001.dollars) || 0;
    _setCapVal("cap-m001", used);
    _setCapVal("cap-m1", used);
    const hdr = document.getElementById("acct-capital-header");
    if (hdr) {
      hdr.textContent = s.paper_mode ? "paper capital" : "live capital";
    }
  }).catch(() => {});
}

function renderFiltered() {
  const filtered = currentDept === "all"
    ? allTrades
    : allTrades.filter(t => t.source === currentDept);

  renderSummaryFromTrades(filtered);
  renderTradeList(filtered);
}

function renderSummaryFromTrades(trades) {
  const wins = trades.filter(t => t.pnl > 0);
  const losses = trades.filter(t => t.pnl <= 0);
  const totalPnl = trades.reduce((s, t) => s + t.pnl, 0);
  const winRate = trades.length > 0 ? Math.round(wins.length / trades.length * 100) : 0;
  const grossWin = wins.reduce((s, t) => s + t.pnl, 0);
  const grossLoss = Math.abs(losses.reduce((s, t) => s + t.pnl, 0));
  const pf = grossLoss > 0 ? (grossWin / grossLoss).toFixed(2) : grossWin > 0 ? "∞" : "—";
  const avgWin = wins.length > 0 ? grossWin / wins.length : 0;
  const avgLoss = losses.length > 0 ? -grossLoss / losses.length : 0;
  const best = trades.length > 0 ? Math.max(...trades.map(t => t.pnl)) : 0;
  const worst = trades.length > 0 ? Math.min(...trades.map(t => t.pnl)) : 0;

  _setText("stat-total-pnl", _fmtMoney(totalPnl), totalPnl >= 0 ? "positive" : "negative");
  _setText("stat-win-rate", `${winRate}%`);
  _setText("stat-trades", `${wins.length}W ${losses.length}L`);
  _setText("stat-pf", pf);
  _setText("stat-avg-win", _fmtMoney(avgWin));
  _setText("stat-avg-loss", _fmtMoney(avgLoss));
  _setText("stat-best", _fmtMoney(best));
  _setText("stat-worst", _fmtMoney(worst));
}

function renderTradeList(list) {
  const el = document.getElementById("acct-trade-list");
  if (!el) return;
  if (!list || list.length === 0) {
    el.innerHTML = `<div class="log-empty">No trades recorded yet.</div>`;
    return;
  }
  el.innerHTML = list.map(t => {
    const pnlClass = t.pnl >= 0 ? "positive" : "negative";
    const srcLabel = "M001";
    const srcClass = "dept-algo";
    const paper = t.paper ? ' <span class="trade-paper-tag">PAPER</span>' : "";
    const date = (t.entry_time || "").slice(0, 10);
    const time = (t.entry_time || "").slice(11, 16);
    const reason = _fmtReason(t.exit_reason);
    return `
      <div class="acct-trade-card" onclick="showDetail('${t.trade_id}', '${t.source}')">
        <div class="acct-trade-top">
          <span class="acct-dept-tag ${srcClass}">${srcLabel}</span>
          <span class="acct-dir-tag">${(t.direction || "").toUpperCase()}</span>
          <span class="acct-symbol">${_shortSymbol(t.symbol)}</span>
          ${paper}
          <span class="acct-trade-pnl ${pnlClass}">${_fmtMoney(t.pnl)}</span>
        </div>
        <div class="acct-trade-bottom">
          <span class="acct-trade-date">${date} ${time}</span>
          <span class="acct-trade-reason">${reason}</span>
          <span class="acct-trade-contracts">${t.contracts} ct</span>
        </div>
      </div>
    `;
  }).join("");
}

function renderDailyChart(daily) {
  const el = document.getElementById("acct-bars");
  if (!el || !daily || daily.length === 0) {
    if (el) el.innerHTML = `<div class="log-empty">No daily data yet.</div>`;
    return;
  }
  const maxAbs = Math.max(...daily.map(d => Math.abs(d.pnl)), 1);
  el.innerHTML = daily.map(d => {
    const pct = Math.abs(d.pnl) / maxAbs * 100;
    const cls = d.pnl >= 0 ? "bar-positive" : "bar-negative";
    const label = d.date.slice(5);
    return `
      <div class="acct-bar-row">
        <span class="acct-bar-date">${label}</span>
        <div class="acct-bar-track">
          <div class="acct-bar-fill ${cls}" style="width:${pct}%"></div>
        </div>
        <span class="acct-bar-val ${d.pnl >= 0 ? 'positive' : 'negative'}">${_fmtMoney(d.pnl)}</span>
      </div>
    `;
  }).join("");
}

async function showDetail(tradeId, source) {
  try {
    // Only model 001 trades exist now (manual is dismantled).
    const url = `/api/model/model001/trade/${tradeId}`;
    const res = await fetch(url);
    const data = await res.json();
    const t = data.trade || data;
    if (!t) return;

    const detail = document.getElementById("acct-trade-detail");
    detail.classList.remove("hidden");
    // List stays visible so trade context never disappears.
    detail.scrollIntoView({ behavior: "smooth", block: "start" });

    const dir = (t.direction || "").toUpperCase();
    const sym = _shortSymbol(t.option_symbol || t.symbol || "");
    _setText("detail-title", `${dir} ${sym}`);

    _setText("detail-subtitle", `MODEL 001 | ${t.entry_time || t.timestamp || ""} | ${t.exit_reason || ""}`);

    const pnl = Number(t.pnl_dollar || t.pnl || 0);
    const pnlPct = Number(t.pnl_pct || 0);
    const entryPrice = Number(t.entry_price || 0);
    const exitPrice = Number(t.exit_price || 0);
    const contracts = t.entry_contracts || t.contracts || 0;
    const mfe = Number(t.max_pnl_pct || t.mfe_pct || 0);
    const mae = Number(t.min_pnl_pct || t.mae_pct || 0);

    const summary = document.getElementById("detail-summary");
    summary.innerHTML = `
      <div class="log-summary-card">
        <span class="log-summary-label">P&L</span>
        <span class="log-summary-value ${pnl >= 0 ? 'positive' : 'negative'}">
          ${_fmtMoney(pnl)} (${pnlPct.toFixed(1)}%)
        </span>
      </div>
      <div class="log-summary-card">
        <span class="log-summary-label">Entry</span>
        <span class="log-summary-value">$${entryPrice.toFixed(2)} x ${contracts}</span>
      </div>
      <div class="log-summary-card">
        <span class="log-summary-label">Exit</span>
        <span class="log-summary-value">$${exitPrice.toFixed(2)}</span>
      </div>
      <div class="log-summary-card">
        <span class="log-summary-label">MFE / MAE</span>
        <span class="log-summary-value">+${mfe.toFixed(1)}% / ${mae.toFixed(1)}%</span>
      </div>
    `;

    const events = t.events || [];
    const eventsEl = document.getElementById("detail-events");
    if (events.length === 0) {
      eventsEl.innerHTML = `<div class="log-empty">No events.</div>`;
    } else {
      eventsEl.innerHTML = events.map(e => `
        <div class="log-event">
          <span class="log-event-time">${(e.timestamp || "").slice(11, 19)}</span>
          <span class="log-event-type">${e.event_type}</span>
          <span class="log-event-detail">${JSON.stringify(e.data || {}).slice(0, 120)}</span>
        </div>
      `).join("");
    }

    document.getElementById("detail-raw").textContent = JSON.stringify(t, null, 2);
  } catch (e) {
    console.error("Detail load failed:", e);
  }
}

function closeDetail() {
  // Detail panel must stay visible. Just scroll back to the list.
  const list = document.getElementById("acct-trade-list");
  if (list) list.scrollIntoView({ behavior: "smooth", block: "start" });
}

function _fmtMoney(v) {
  const n = Number(v || 0);
  const sign = n >= 0 ? "+" : "";
  return `${sign}$${Math.abs(n).toFixed(0)}`;
}

function _fmtReason(r) {
  return (r || "").replace(/_/g, " ").replace(/\b\w/g, c => c.toUpperCase());
}

function _shortSymbol(sym) {
  if (!sym) return "—";
  const m = sym.match(/^(\w+?)(\d{6})([CP])(\d{8})$/);
  if (!m) return sym;
  const strike = parseInt(m[4]) / 1000;
  return `${m[1]} ${strike}${m[3]}`;
}

function _setText(id, text, cls) {
  const el = document.getElementById(id);
  if (!el) return;
  el.textContent = text;
  if (cls) {
    el.classList.remove("positive", "negative");
    el.classList.add(cls);
  }
}

function _setCapVal(id, val) {
  const el = document.getElementById(id);
  if (!el) return;
  el.textContent = `$${Math.abs(val).toLocaleString(undefined, {maximumFractionDigits: 0})}`;
}

refreshAll();
setInterval(refreshAll, 15000);
