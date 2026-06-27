// Accounting — calendar + period totals + daily history.

const MONTH_NAMES = ["January","February","March","April","May","June",
  "July","August","September","October","November","December"];

let viewYear, viewMonth;     // currently displayed month
let viewOwner = "";          // empty = all models

function $(id) { return document.getElementById(id); }

function fmtUSD(n, opts = {}) {
  if (n === null || n === undefined || isNaN(n)) return "—";
  const sign = opts.signed && n > 0 ? "+" : "";
  return sign + "$" + Number(n).toLocaleString(undefined, {
    minimumFractionDigits: 2, maximumFractionDigits: 2,
  });
}
function fmtUSDCompact(n) {
  if (n === null || n === undefined || isNaN(n) || n === 0) return "$0";
  const sign = n > 0 ? "+" : "−";
  const a = Math.abs(n);
  if (a >= 1000) return sign + "$" + (a / 1000).toFixed(1) + "k";
  return sign + "$" + a.toFixed(0);
}
function fmtPct(n, opts = {}) {
  if (n === null || n === undefined || isNaN(n)) return "—";
  const sign = opts.signed && n > 0 ? "+" : "";
  return sign + Number(n).toFixed(2) + "%";
}
function pnlClass(n) {
  if (n === null || n === undefined || isNaN(n) || n === 0) return "pnl-zero";
  return n > 0 ? "pnl-pos" : "pnl-neg";
}

// ── URL helpers ────────────────────────────────────────────────────
function qs(params) {
  const e = Object.entries(params).filter(([_, v]) => v !== null && v !== "" && v !== undefined);
  if (e.length === 0) return "";
  return "?" + e.map(([k, v]) => `${k}=${encodeURIComponent(v)}`).join("&");
}

// ── Calendar render ─────────────────────────────────────────────────
function pnlTier(pnl) {
  if (pnl === 0) return "";
  if (pnl > 200)  return "cal-pos-high";
  if (pnl > 50)   return "cal-pos-mid";
  if (pnl > 0)    return "cal-pos-low";
  if (pnl < -200) return "cal-neg-high";
  if (pnl < -50)  return "cal-neg-mid";
  return "cal-neg-low";
}

async function loadMonth() {
  $("month-label").textContent = `${MONTH_NAMES[viewMonth - 1]} ${viewYear}`;
  $("m-month-label").textContent = `${MONTH_NAMES[viewMonth - 1]} ${viewYear}`;

  const params = qs({ owner: viewOwner });
  const calResp = await fetch(`/api/pnl/calendar/${viewYear}/${viewMonth}${params}`,
                              { cache: "no-store" }).then(r => r.json());

  renderCalendar(calResp.days);

  // Also fetch month metrics
  const monthResp = await fetch(`/api/pnl/month/${viewYear}/${viewMonth}${params}`,
                                 { cache: "no-store" }).then(r => r.json());
  renderMonthMetrics(monthResp);
}

function renderCalendar(days) {
  const grid = $("cal-grid");
  if (!days || days.length === 0) {
    grid.innerHTML = `<div class="dash-trades-empty" style="grid-column: 1 / -1;">no data</div>`;
    return;
  }

  // Calendar starts on Sunday. Compute leading empty cells.
  const firstDate = new Date(days[0].date + "T00:00:00");
  const firstDay = firstDate.getDay();   // 0 = Sun
  const todayISO = new Date().toISOString().slice(0, 10);

  const cells = [];
  for (let i = 0; i < firstDay; i++) {
    cells.push(`<div class="acc-cal-cell is-other-month"></div>`);
  }
  let monthTotal = 0;
  let dayCount = 0;
  for (const d of days) {
    const pnl = d.realized_pnl;
    const tier = pnlTier(pnl);
    const isToday = d.date === todayISO;
    monthTotal += pnl;
    if (d.trade_count > 0) dayCount++;
    const dayN = parseInt(d.date.slice(8, 10), 10);
    const hasTrades = d.trade_count > 0;
    cells.push(`
      <div class="acc-cal-cell ${tier} ${isToday ? 'is-today' : ''} ${hasTrades ? 'has-trades' : ''}"
           ${hasTrades ? `onclick="openDayModal('${d.date}')"` : ''}
           title="${d.date}${hasTrades ? ` · ${d.trade_count} trades` : ''}">
        <span class="acc-cal-day">${dayN}</span>
        ${hasTrades ? `
          <span class="acc-cal-pnl ${pnlClass(pnl)}">${fmtUSDCompact(pnl)}</span>
          <span class="acc-cal-count">${d.trade_count}T · ${d.win_count}W ${d.loss_count}L</span>
        ` : ''}
      </div>
    `);
  }

  // Trailing empty cells to round out the last week
  while (cells.length % 7 !== 0) {
    cells.push(`<div class="acc-cal-cell is-other-month"></div>`);
  }

  grid.innerHTML = cells.join("");
  $("cal-summary").textContent =
    `${dayCount} trading days · total ${fmtUSDCompact(monthTotal)}`;
}

function renderMonthMetrics(m) {
  $("m-realized").textContent = fmtUSD(m.realized_pnl, { signed: true });
  $("m-realized").className = "mono " + pnlClass(m.realized_pnl);
  $("m-trades").textContent = m.trade_count || 0;
  $("m-wl").textContent =
    `${m.win_count || 0} / ${m.loss_count || 0} / ${m.breakeven_count || 0}`;
  $("m-wr").textContent = m.trade_count
    ? fmtPct(m.win_rate * 100) : "—";
  $("m-pf").textContent = m.profit_factor != null
    ? Number(m.profit_factor).toFixed(2) : "—";
  $("m-gp").textContent = fmtUSD(m.gross_profit);
  $("m-gl").textContent = fmtUSD(m.gross_loss);
  $("m-avg").textContent = m.trade_count
    ? `${fmtUSD(m.avg_win)} / ${fmtUSD(m.avg_loss)}` : "—";
  $("m-lw").textContent = fmtUSD(m.largest_win);
  $("m-lw").className = "mono " + pnlClass(m.largest_win);
  $("m-ll").textContent = fmtUSD(m.largest_loss);
  $("m-ll").className = "mono " + pnlClass(m.largest_loss);
  $("m-mdd").textContent = fmtUSD(-m.max_drawdown);
  $("m-mdd").className = "mono " + (m.max_drawdown > 0 ? "pnl-neg" : "pnl-zero");
}

// ── Period totals strip ─────────────────────────────────────────────
async function loadPeriodTotals() {
  const owner = viewOwner;
  const ownerQ = owner ? `?owner=${encodeURIComponent(owner)}` : "";
  const today = new Date();
  const yyyy = today.getFullYear();
  const yyyymm = String(yyyy) + "-" + String(today.getMonth() + 1).padStart(2, "0");

  // WTD: from last Sunday to today
  const wkDay = today.getDay();
  const sunday = new Date(today);
  sunday.setDate(today.getDate() - wkDay);
  const sundayISO = sunday.toISOString().slice(0, 10);
  const todayISO = today.toISOString().slice(0, 10);

  const [tToday, tWTD, tMTD, tYTD, tLife] = await Promise.all([
    fetch(`/api/pnl/today${ownerQ}`,                      { cache: "no-store" }).then(r => r.json()),
    fetch(`/api/pnl/range?start=${sundayISO}&end=${todayISO}${owner ? `&owner=${owner}` : ""}`,
          { cache: "no-store" }).then(r => r.json()),
    fetch(`/api/pnl/month/${yyyy}/${today.getMonth() + 1}${ownerQ}`,
          { cache: "no-store" }).then(r => r.json()),
    fetch(`/api/pnl/year/${yyyy}${ownerQ}`,               { cache: "no-store" }).then(r => r.json()),
    fetch(`/api/pnl/lifetime${ownerQ}`,                   { cache: "no-store" }).then(r => r.json()),
  ]);

  setPeriod("t-today", tToday);
  setPeriod("t-wtd",   tWTD);
  setPeriod("t-mtd",   tMTD);
  setPeriod("t-ytd",   tYTD);
  setPeriod("t-life",  tLife);
}

function setPeriod(prefix, r) {
  const val = $(prefix);
  const sub = $(prefix + "-sub");
  val.textContent = fmtUSD(r.realized_pnl, { signed: true });
  val.className = "dash-metric-val mono " + pnlClass(r.realized_pnl);
  if (r.trade_count) {
    sub.textContent = `${r.trade_count}T · WR ${fmtPct(r.win_rate * 100)}`;
  } else {
    sub.textContent = "no trades";
  }
}

// ── Daily P&L table ─────────────────────────────────────────────────
async function loadDailyTable() {
  const ownerQ = viewOwner ? `?owner=${encodeURIComponent(viewOwner)}` : "";
  const resp = await fetch(`/api/pnl/daily${ownerQ}`,
                            { cache: "no-store" }).then(r => r.json());
  const days = resp.days || [];
  const tbody = $("daily-tbody");
  if (days.length === 0) {
    tbody.innerHTML = `<tr><td colspan="9" class="dash-trades-empty">no trades in the last 30 days</td></tr>`;
    $("daily-summary").textContent = "0 trading days";
    return;
  }
  // Newest first
  const sorted = [...days].sort((a, b) => b.date.localeCompare(a.date));
  tbody.innerHTML = sorted.map(d => {
    const cls = pnlClass(d.realized_pnl);
    const byModelStr = Object.entries(d.by_model || {})
      .map(([m, p]) => `${m}: ${fmtUSDCompact(p)}`)
      .join("  ·  ") || "—";
    const be = d.breakeven_count || 0;
    return `<tr ${d.trade_count > 0 ? `onclick="openDayModal('${d.date}')" style="cursor:pointer"` : ''}>
      <td>${d.date}</td>
      <td class="r">${d.trade_count}</td>
      <td class="r">${d.win_count}</td>
      <td class="r">${d.loss_count}</td>
      <td class="r ${be > 0 ? '' : 'pnl-zero'}">${be}</td>
      <td class="r pnl-pos">${fmtUSD(d.largest_win)}</td>
      <td class="r pnl-neg">${fmtUSD(d.largest_loss)}</td>
      <td class="r ${cls}">${fmtUSD(d.realized_pnl, { signed: true })}</td>
      <td>${byModelStr}</td>
    </tr>`;
  }).join("");
  const total = days.reduce((a, d) => a + d.realized_pnl, 0);
  $("daily-summary").textContent =
    `${days.length} days · ${fmtUSD(total, { signed: true })}`;
}

// ── Day drill-down modal ────────────────────────────────────────────
async function openDayModal(dateISO) {
  $("day-modal").style.display = "";
  $("day-modal-title").textContent = `Trades on ${dateISO}`;
  $("day-modal-content").innerHTML = "loading…";
  try {
    // Fetch m001+m002 trades for the day (filter client-side by date)
    const [m1, m2] = await Promise.all([
      fetch(`/api/model/model001/trades?limit=200`, { cache: "no-store" })
        .then(r => r.json()).catch(() => ({ trades: [] })),
      fetch(`/api/model/model002/trades?limit=200`, { cache: "no-store" })
        .then(r => r.json()).catch(() => ({ trades: [] })),
    ]);
    // `/api/model/{model}/trades` returns a BARE LIST (not {trades:[…]}).
    // Tolerate both shapes — same defensive pattern log.js uses — so a
    // shape mismatch doesn't silently show "No trades on this date".
    const m1Trades = Array.isArray(m1) ? m1 : (m1 && m1.trades) || [];
    const m2Trades = Array.isArray(m2) ? m2 : (m2 && m2.trades) || [];
    const all = [
      ...m1Trades.map(t => ({ ...t, _model: "m001" })),
      ...m2Trades.map(t => ({ ...t, _model: "m002" })),
    ].filter(t => t.date === dateISO);

    if (all.length === 0) {
      $("day-modal-content").innerHTML = `<div class="dash-trades-empty">No trades on this date.</div>`;
      return;
    }
    all.sort((a, b) => (a.exit_time || "").localeCompare(b.exit_time || ""));
    const total = all.reduce((a, t) => a + (t.pnl_dollar || 0), 0);
    $("day-modal-content").innerHTML = `
      <div style="margin-bottom: 10px; color: var(--dim);">
        ${all.length} trades · day P&L
        <span class="${pnlClass(total)}"><strong>${fmtUSD(total, { signed: true })}</strong></span>
      </div>
      <table class="mono">
        <thead>
          <tr><th>time</th><th>model</th><th>dir</th><th>osi</th>
              <th class="r">ct</th><th class="r">entry</th><th class="r">exit</th>
              <th class="r">pnl</th><th>reason</th></tr>
        </thead>
        <tbody>
          ${all.map(t => {
            const time = (t.exit_time || t.entry_time || "").slice(11, 19);
            const cls = pnlClass(t.pnl_dollar);
            const tid = t.trade_id || "";
            const model = t._model === "m001" ? "model001" : "model002";
            // F35 fix: escape before interpolating into onclick literal.
            const _tidE = (window.mhEscape || String)(tid);
            const _modelE = (window.mhEscape || String)(model);
            const click = tid
              ? `class="td-row-clickable" onclick="closeDayModal(); openTradeDetail('${_modelE}','${_tidE}')"`
              : "";
            return `<tr ${click}>
              <td>${time}</td>
              <td>${t._model}</td>
              <td>${t.direction || ""}</td>
              <td>${t.option_symbol || "—"}</td>
              <td class="r">${t.entry_contracts || "—"}</td>
              <td class="r">${t.entry_price != null ? "$" + Number(t.entry_price).toFixed(2) : "—"}</td>
              <td class="r">${t.exit_price != null ? "$" + Number(t.exit_price).toFixed(2) : "—"}</td>
              <td class="r ${cls}">${fmtUSD(t.pnl_dollar, { signed: true })}</td>
              <td>${t.exit_reason || "—"}</td>
            </tr>`;
          }).join("")}
        </tbody>
      </table>
    `;
  } catch (e) {
    $("day-modal-content").innerHTML = `<div class="dash-trades-empty">Error loading: ${e}</div>`;
  }
}

function closeDayModal() {
  $("day-modal").style.display = "none";
}

// ── Equity + drawdown charts ────────────────────────────────────────
let _equityChart = null;
let _ddChart = null;

function chartCommonOptions() {
  return {
    layout: {
      background: { color: 'transparent' },
      textColor: '#a0a0b0',
      fontFamily: 'ui-monospace, SF Mono, Menlo, monospace',
      fontSize: 11,
    },
    grid: {
      vertLines: { color: 'rgba(255,255,255,0.04)' },
      horzLines: { color: 'rgba(255,255,255,0.04)' },
    },
    rightPriceScale: {
      borderColor: 'rgba(255,255,255,0.08)',
      scaleMargins: { top: 0.1, bottom: 0.1 },
    },
    timeScale: {
      borderColor: 'rgba(255,255,255,0.08)',
      timeVisible: false,
      secondsVisible: false,
    },
    crosshair: { mode: 1 },
    handleScroll: { mouseWheel: false, pressedMouseMove: true },
    handleScale: { mouseWheel: false, pinch: true },
  };
}

async function loadEquityChart() {
  if (typeof LightweightCharts === "undefined") {
    $("equity-fallback").style.display = "";
    return;
  }
  // No `starting_equity=...` — server pulls the real IBKR start-of-day
  // equity from market_stream.get_session_starting_equity(). Don't
  // hardcode literals like $3000 here; the account isn't $3000 and the
  // chart would lie about your real baseline.
  const ownerQ = viewOwner ? `?owner=${encodeURIComponent(viewOwner)}` : "";
  const resp = await fetch(`/api/pnl/equity-curve${ownerQ}`,
                            { cache: "no-store" }).then(r => r.json());
  const pts = resp.points || [];

  // Build (or rebuild) equity chart
  const equityEl = $("equity-chart");
  equityEl.innerHTML = "";
  if (pts.length === 0) {
    equityEl.innerHTML = `<div class="dash-trades-empty" style="padding:60px 0;">no trade history yet</div>`;
    $("equity-summary").textContent = "—";
  } else {
    _equityChart = LightweightCharts.createChart(equityEl, {
      ...chartCommonOptions(),
      height: 240,
    });
    const series = _equityChart.addAreaSeries({
      lineColor: '#00e676',
      topColor: 'rgba(0,230,118,0.20)',
      bottomColor: 'rgba(0,230,118,0)',
      lineWidth: 2,
    });
    series.setData(pts.map(p => ({ time: p.date, value: p.equity })));
    _equityChart.timeScale().fitContent();

    // Anchor "from" to the starting_equity baseline the API was called
    // with — NOT pts[0].equity. With only N=1 trading day, pts[0] already
    // includes day 1's PnL, so first==last and the summary would read
    // "$3173 → $3173 (0%)" instead of the true "$3000 → $3173 (+5.77%)".
    const from = (resp.starting_equity != null && resp.starting_equity > 0)
      ? resp.starting_equity
      : pts[0].equity;
    const last = pts[pts.length - 1].equity;
    const totalPct = from > 0 ? ((last - from) / from * 100).toFixed(2) : "—";
    $("equity-summary").textContent =
      `${pts.length} days · $${from.toFixed(0)} → $${last.toFixed(0)} (${totalPct}%)`;
  }

  // Drawdown chart
  const ddEl = $("dd-chart");
  ddEl.innerHTML = "";
  if (pts.length === 0) {
    ddEl.innerHTML = `<div class="dash-trades-empty" style="padding:60px 0;">no drawdown data</div>`;
    $("dd-summary").textContent = "—";
  } else {
    _ddChart = LightweightCharts.createChart(ddEl, {
      ...chartCommonOptions(),
      height: 160,
      rightPriceScale: {
        borderColor: 'rgba(255,255,255,0.08)',
        scaleMargins: { top: 0.1, bottom: 0.05 },
      },
    });
    const ddSeries = _ddChart.addAreaSeries({
      lineColor: '#ff4d6d',
      topColor: 'rgba(255,77,109,0.30)',
      bottomColor: 'rgba(255,77,109,0)',
      lineWidth: 2,
    });
    // Plot drawdown as NEGATIVE so the chart visually goes "underwater"
    ddSeries.setData(pts.map(p => ({ time: p.date, value: -p.drawdown })));
    _ddChart.timeScale().fitContent();

    const maxDD = Math.max(...pts.map(p => p.drawdown));
    const maxDDPct = Math.max(...pts.map(p => p.drawdown_pct));
    $("dd-summary").textContent =
      `max −$${maxDD.toFixed(0)} (−${maxDDPct.toFixed(2)}%)`;
  }
}

// ── Risk-adjusted metrics ───────────────────────────────────────────
async function loadRiskMetrics() {
  const ownerQ = viewOwner ? `?owner=${encodeURIComponent(viewOwner)}` : "";
  const r = await fetch(`/api/pnl/lifetime${ownerQ}`,
                          { cache: "no-store" }).then(rr => rr.json());

  function setRisk(elId, val, suffix = "") {
    const el = $(elId);
    if (val === null || val === undefined) {
      el.textContent = "—";
      el.className = "dash-metric-val mono pnl-zero";
    } else {
      el.textContent = (typeof val === "number" ? val.toFixed(2) : val) + suffix;
      const klass = typeof val === "number"
        ? (val > 0 ? "pnl-pos" : val < 0 ? "pnl-neg" : "pnl-zero")
        : "";
      el.className = "dash-metric-val mono " + klass;
    }
  }

  setRisk("r-sharpe",  r.sharpe);
  setRisk("r-sortino", r.sortino);
  setRisk("r-calmar",  r.calmar);
  setRisk("r-exp", r.expectancy ? "$" + r.expectancy.toFixed(2) : null);
  setRisk("r-mdd", r.max_drawdown ? "$" + r.max_drawdown.toFixed(2) : null);
  const expSub = $("r-exp-sub");
  if (expSub) expSub.textContent = `over ${r.trade_count || 0} trades`;
}

// ── Monthly returns matrix ──────────────────────────────────────────
let _matrixYear;

const _MONTH_ABBR = ["Jan","Feb","Mar","Apr","May","Jun",
                     "Jul","Aug","Sep","Oct","Nov","Dec"];

async function loadMatrix() {
  $("matrix-year-label").textContent = _matrixYear;
  const ownerQ = viewOwner ? `?owner=${encodeURIComponent(viewOwner)}` : "";
  const r = await fetch(`/api/pnl/monthly-matrix/${_matrixYear}${ownerQ}`,
                          { cache: "no-store" }).then(rr => rr.json());
  const cells = r.cells || [];
  $("matrix-annual").textContent =
    `total ${fmtUSDCompact(r.annual_total)} · ${r.annual_trades || 0} trades`;
  $("matrix-grid").innerHTML = cells.map(c => {
    const empty = c.trade_count === 0;
    const tier = empty ? "" : pnlTier(c.realized_pnl);
    const cls = empty ? "pnl-zero" : pnlClass(c.realized_pnl);
    return `<div class="acc-matrix-cell ${tier} ${empty ? 'is-empty' : ''}">
      <span class="acc-matrix-month">${_MONTH_ABBR[c.month - 1]}</span>
      <span class="acc-matrix-pnl ${cls}">${empty ? "—" : fmtUSDCompact(c.realized_pnl)}</span>
      <span class="acc-matrix-sub">${c.trade_count}T${c.trade_count > 0 ? " · " + fmtPct(c.win_rate * 100) : ""}</span>
    </div>`;
  }).join("");
}

function changeMatrixYear(delta) {
  _matrixYear += delta;
  loadMatrix();
}

// ── Driver ──────────────────────────────────────────────────────────
function changeMonth(delta) {
  viewMonth += delta;
  if (viewMonth > 12) { viewMonth = 1; viewYear++; }
  if (viewMonth < 1)  { viewMonth = 12; viewYear--; }
  loadMonth();
}

// Live portfolio value from IBKR — server pulls NetLiquidation + today's
// realized + unrealized PnL via /api/accounting/portfolio (cached in
// market_stream, refreshed every 15s server-side).
async function loadPortfolio() {
  try {
    const r = await fetch("/api/accounting/portfolio", { cache: "no-store" });
    const d = await r.json();
    const val = $("t-portfolio");
    const sub = $("t-portfolio-sub");
    if (!val) return;
    if (d.portfolio_value > 0) {
      val.textContent = fmtUSD(d.portfolio_value);
    }
    if (sub) {
      const pnl = d.today_pnl;
      const pct = d.today_change_pct;
      if (pnl != null && pct != null) {
        const sign = pnl >= 0 ? "+" : "";
        sub.textContent = `${sign}${fmtUSD(pnl)} · ${sign}${Number(pct).toFixed(2)}% today`;
        sub.className = "dash-metric-sub mono " +
          (pnl > 0 ? "pnl-pos" : pnl < 0 ? "pnl-neg" : "pnl-zero");
      }
    }
  } catch (e) { /* leave whatever was rendered last */ }
}

async function refreshAll() {
  await Promise.all([
    loadPortfolio(),
    loadMonth(),
    loadPeriodTotals(),
    loadDailyTable(),
    loadEquityChart(),
    loadRiskMetrics(),
    loadMatrix(),
  ]);
}

document.addEventListener("DOMContentLoaded", () => {
  const today = new Date();
  viewYear = today.getFullYear();
  viewMonth = today.getMonth() + 1;
  _matrixYear = today.getFullYear();

  $("month-prev").addEventListener("click", () => changeMonth(-1));
  $("month-next").addEventListener("click", () => changeMonth(+1));
  $("matrix-year-prev").addEventListener("click", () => changeMatrixYear(-1));
  $("matrix-year-next").addEventListener("click", () => changeMatrixYear(+1));
  $("owner-select").addEventListener("change", (ev) => {
    viewOwner = ev.target.value;
    refreshAll();
  });
  document.getElementById("day-modal").addEventListener("click", (ev) => {
    if (ev.target.id === "day-modal") closeDayModal();
  });

  // Show paper/cash mode hint
  fetch("/api/system/mode", { cache: "no-store" })
    .then(r => r.json())
    .then(d => {
      const mode = d.live ? "live · cash" : "paper · simulated";
      $("mode-hint").textContent = `Mode · ${mode}`;
    })
    .catch(() => {});

  refreshAll();
  // Poll portfolio value every 10s so the live IBKR value ticks on this
  // page too (other panels are mostly daily-resolution, so we don't need
  // to re-fetch everything).
  setInterval(loadPortfolio, 10000);
});
