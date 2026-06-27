// ── Accounting Page ──
let currentDept = "all";
let trades = [];

function setDept(dept) {
  currentDept = dept;
  document.querySelectorAll(".acct-tab").forEach(t => t.classList.remove("active"));
  const tab = document.getElementById(`tab-${dept}`);
  if (tab) tab.classList.add("active");
  refreshAccounting();
}

async function refreshAccounting() {
  try {
    const deptParam = currentDept === "all" ? "" : `&department=${currentDept}`;
    const [summaryRes, tradesRes, dailyRes, capitalRes] = await Promise.all([
      fetch(`/api/accounting/summary?${deptParam}`),
      fetch(`/api/accounting/trades?limit=100${deptParam}`),
      fetch(`/api/accounting/daily?days=30${deptParam}`),
      fetch(`/api/accounting/capital`),
    ]);
    const summary = await summaryRes.json();
    const tradesData = await tradesRes.json();
    const daily = await dailyRes.json();
    const capital = await capitalRes.json();

    renderCapital(capital);
    renderSummary(summary);
    renderTradeList(tradesData.trades || []);
    renderDailyChart(daily.daily || []);
    trades = tradesData.trades || [];
  } catch (e) {
    console.error("Accounting refresh failed:", e);
  }
}

function renderCapital(c) {
  if (!c) return;
  const paper = c.paper || {};
  const real = c.real || {};
  const pm = paper.manual || {};
  const pa = paper.algo || {};
  const rm = real.manual || {};
  const ra = real.algo || {};

  // Trading capital
  _setCapVal("cap-paper-manual", pm.trading_capital || 0);
  _setCapVal("cap-paper-algo", pa.trading_capital || 0);

  // Vault
  _setCapVal("vault-paper-manual", pm.vault || 0, true);
  _setCapVal("vault-paper-algo", pa.vault || 0, true);

  // Real
  const rmTotal = (rm.trading_capital || 0) + (rm.vault || 0);
  const raTotal = (ra.trading_capital || 0) + (ra.vault || 0);
  _setCapVal("cap-real-manual", rmTotal);
  _setCapVal("cap-real-algo", raTotal);
}

function _setCapVal(id, val, alwaysPositive) {
  const el = document.getElementById(id);
  if (!el) return;
  el.textContent = `$${Math.abs(val).toLocaleString(undefined, {maximumFractionDigits: 0})}`;
  if (alwaysPositive) {
    el.className = 'acct-stat-value' + (val > 0 ? ' positive' : '');
  } else {
    el.className = 'acct-stat-value' + (val > 0 ? ' positive' : val < 0 ? ' negative' : '');
  }
}

function renderSummary(s) {
  _setText("stat-total-pnl", _fmtMoney(s.total_pnl), s.total_pnl >= 0 ? "positive" : "negative");
  _setText("stat-win-rate", `${s.win_rate || 0}%`);
  _setText("stat-trades", `${s.wins || 0}W ${s.losses || 0}L`);
  _setText("stat-pf", s.profit_factor || "—");
  _setText("stat-avg-win", _fmtMoney(s.avg_win));
  _setText("stat-avg-loss", _fmtMoney(s.avg_loss));
  _setText("stat-best", _fmtMoney(s.best_trade));
  _setText("stat-worst", _fmtMoney(s.worst_trade));
}

function renderTradeList(list) {
  const el = document.getElementById("acct-trade-list");
  if (!el) return;
  if (!list || list.length === 0) {
    el.innerHTML = `<div class="log-empty">No trades recorded yet.</div>`;
    return;
  }
  el.innerHTML = list.map(t => {
    const pnl = Number(t.pnl_dollar || 0);
    const pnlClass = pnl >= 0 ? "positive" : "negative";
    const dept = (t.department || "").toUpperCase();
    const deptClass = dept === "ALGO" ? "dept-algo" : "dept-manual";
    const paper = t.paper_mode ? ' <span class="trade-paper-tag">PAPER</span>' : "";
    const date = (t.entry_time || "").slice(0, 10);
    const time = (t.entry_time || "").slice(11, 16);
    const reason = _fmtReason(t.exit_reason || "");
    return `
      <div class="acct-trade-card" onclick="showDetail('${t.trade_id}')">
        <div class="acct-trade-top">
          <span class="acct-dept-tag ${deptClass}">${dept}</span>
          <span class="acct-dir-tag">${(t.direction || "").toUpperCase()}</span>
          <span class="acct-symbol">${_shortSymbol(t.option_symbol)}</span>
          ${paper}
          <span class="acct-trade-pnl ${pnlClass}">${_fmtMoney(pnl)}</span>
        </div>
        <div class="acct-trade-bottom">
          <span class="acct-trade-date">${date} ${time}</span>
          <span class="acct-trade-reason">${reason}</span>
          <span class="acct-trade-contracts">${t.entry_contracts || 0} ct</span>
        </div>
      </div>
    `;
  }).join("");
}

function renderDailyChart(daily) {
  const el = document.getElementById("acct-bars");
  if (!el || !daily || daily.length === 0) {
    if (el) el.innerHTML = `<div class="log-empty">No daily data.</div>`;
    return;
  }
  const maxAbs = Math.max(...daily.map(d => Math.abs(d.pnl)), 1);
  el.innerHTML = daily.map(d => {
    const pct = Math.abs(d.pnl) / maxAbs * 100;
    const cls = d.pnl >= 0 ? "bar-positive" : "bar-negative";
    const label = d.date.slice(5); // MM-DD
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

async function showDetail(tradeId) {
  try {
    const res = await fetch(`/api/accounting/trade/${tradeId}`);
    const data = await res.json();
    if (!data.trade) return;

    const t = data.trade;
    const detail = document.getElementById("acct-trade-detail");
    const list = document.getElementById("acct-trade-list");
    detail.classList.remove("hidden");
    list.classList.add("hidden");

    _setText("detail-title",
      `${(t.direction || "").toUpperCase()} ${_shortSymbol(t.option_symbol)}`,
    );
    _setText("detail-subtitle",
      `${(t.department || "").toUpperCase()} | ${t.entry_time || ""} | ${t.exit_reason || ""}`,
    );

    const pnl = Number(t.pnl_dollar || 0);
    const summary = document.getElementById("detail-summary");
    summary.innerHTML = `
      <div class="log-summary-card">
        <span class="log-summary-label">P&L</span>
        <span class="log-summary-value ${pnl >= 0 ? 'positive' : 'negative'}">
          ${_fmtMoney(pnl)} (${Number(t.pnl_pct || 0).toFixed(1)}%)
        </span>
      </div>
      <div class="log-summary-card">
        <span class="log-summary-label">Entry</span>
        <span class="log-summary-value">$${Number(t.entry_price || 0).toFixed(2)} x ${t.entry_contracts}</span>
      </div>
      <div class="log-summary-card">
        <span class="log-summary-label">Exit</span>
        <span class="log-summary-value">$${Number(t.exit_price || 0).toFixed(2)}</span>
      </div>
      <div class="log-summary-card">
        <span class="log-summary-label">MFE / MAE</span>
        <span class="log-summary-value">+${Number(t.max_pnl_pct || 0).toFixed(1)}% / ${Number(t.min_pnl_pct || 0).toFixed(1)}%</span>
      </div>
    `;

    const events = data.trade.events || [];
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
  document.getElementById("acct-trade-detail").classList.add("hidden");
  document.getElementById("acct-trade-list").classList.remove("hidden");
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

refreshAccounting();
setInterval(refreshAccounting, 15000);
