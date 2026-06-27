// ── State ──
let entryDirection = "long";
let entryPct = 0;
let exitPct = 0;
let useBroker = true;
let lastData = null;
let positionActive = false;
let entryInFlight = false;
// manualBuyOverride removed
let serverDisconnected = false;
let summaryHidden = false;

// ── Trade notification state ──
let _prevInFlight = false;
let _prevPositionActive = false;
let _firstSseReceived = false;  // skip transitions on initial page load

function _showToast(text, type) {
  const container = document.getElementById("toast-container");
  if (!container) return;
  const el = document.createElement("div");
  el.className = `toast toast-${type}`;
  el.textContent = text;
  container.appendChild(el);
  setTimeout(() => el.remove(), 4200);
}

function _checkTradeNotifications(inFlight, posActive) {
  if (!_firstSseReceived) {
    _firstSseReceived = true;
    _prevInFlight = inFlight;
    _prevPositionActive = posActive;
    return;
  }
  // Order placed
  if (inFlight && !_prevInFlight) {
    _showToast("Order Placed", "placed");
  }
  // Order filled (inflight cleared, position now active)
  if (!inFlight && _prevInFlight && posActive) {
    _showToast("Filled", "filled");
  }
  // Position closed
  if (!posActive && _prevPositionActive) {
    _showToast("Position Closed", "closed");
  }
  _prevInFlight = inFlight;
  _prevPositionActive = posActive;
}

function _fmtMoney(value) {
  const num = Number(value || 0);
  const abs = Math.abs(num).toFixed(2);
  return `${num < 0 ? "-" : ""}$${abs}`;
}

function _maskValue(value) {
  return summaryHidden ? "••••" : value;
}

function toggleSummaryHidden() {
  summaryHidden = !summaryHidden;
  try {
    localStorage.setItem("project003.summaryHidden", summaryHidden ? "1" : "0");
  } catch (e) {}
  renderSummaryVisibility();
  if (lastData) renderHeader(lastData);
}

function renderSummaryVisibility() {
  const wrap = document.getElementById("hdr-summary");
  const btn = document.getElementById("hdr-summary-hide");
  if (wrap) {
    wrap.classList.toggle("hidden-values", summaryHidden);
  }
  if (btn) {
    btn.classList.toggle("active", summaryHidden);
    btn.title = summaryHidden ? "Show account values" : "Hide account values";
    btn.textContent = summaryHidden ? "◑" : "◐";
  }
}

function _resetPositionView() {
  document.getElementById("st-option").textContent = "—";
  document.getElementById("st-direction").textContent = "—";
  document.getElementById("st-avg").textContent = "—";
  document.getElementById("st-be").textContent = "—";
  const pnlEl = document.getElementById("st-pnl");
  pnlEl.textContent = "—";
  pnlEl.className = "stat-value";
  document.getElementById("st-contracts").textContent = "—";
}

function _setDisconnectedState() {
  serverDisconnected = true;
  positionActive = false;
  entryInFlight = false;
  // manualSellOverride removed
  manualBuyOverride = false;
  // disciplineNeutralized removed
  // pendingSell removed
  _resetPositionView();
  updateExitControlsState();
  updateExitButtonState();
  renderManualOverrides();
  renderPendingBuys([]);
}

// ── Push settings to server ──
function pushSettings() {
  fetch("/api/settings", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      direction: entryDirection,
      position_pct: entryPct,
      use_broker: useBroker,
    }),
  }).catch(() => {});
}

function renderDirectionButtons(dir) {
  const longBtn = document.getElementById("btn-long");
  const shortBtn = document.getElementById("btn-short");
  if (!longBtn || !shortBtn) return;
  longBtn.classList.toggle("active", dir === "long");
  shortBtn.classList.toggle("active", dir === "short");
}

// ── Direction ──
function setDirection(dir) {
  entryDirection = dir;
  renderDirectionButtons(dir);
  pushSettings();
}

// ── Position size ──
function setEntryPct(pct) {
  entryPct = pct;
  const input = document.getElementById("entry-custom");
  input.value = "";
  input.disabled = true;
  document.querySelectorAll(".entry-panel .pct-btn").forEach(b =>
    b.classList.toggle("active", parseInt(b.textContent) === pct)
  );
  pushSettings();
}
function enableEntryCustom() {
  const input = document.getElementById("entry-custom");
  document.querySelectorAll(".entry-panel .pct-btn").forEach(b =>
    b.classList.toggle("active", b.textContent === "Custom")
  );
  input.disabled = false;
  input.value = "0";
  entryPct = 0;
  pushSettings();
  input.focus();
}

// Real-time update as user types custom entry %
document.addEventListener("DOMContentLoaded", () => {
  try {
    summaryHidden = localStorage.getItem("project003.summaryHidden") === "1";
  } catch (e) {
    summaryHidden = false;
  }
  renderSummaryVisibility();

  document.getElementById("entry-custom").addEventListener("input", (e) => {
    let v = parseInt(e.target.value);
    if (isNaN(v)) v = 0;
    if (v > 100) { v = 100; e.target.value = 100; }
    if (v < 0) { v = 0; e.target.value = ""; }
    entryPct = v;
    pushSettings();
  });

  document.getElementById("exit-custom").addEventListener("input", (e) => {
    let v = parseInt(e.target.value);
    if (isNaN(v)) v = 0;
    if (v > 100) { v = 100; e.target.value = 100; }
    if (v < 0) { v = 0; e.target.value = ""; }
    exitPct = v;
    updateExitButtonState();
  });

  pushSettings();
  updateExitControlsState();
  updateExitButtonState();
  document.addEventListener("pointerdown", _armDisciplineAudio, { passive: true });
  document.addEventListener("keydown", _armDisciplineAudio, { passive: true });
});

// ── Exit size ──
function setExitPct(pct) {
  exitPct = pct;
  const input = document.getElementById("exit-custom");
  input.value = "";
  input.disabled = true;
  document.querySelectorAll(".exit-panel .pct-btn").forEach(b =>
    b.classList.toggle("active", parseInt(b.textContent) === pct)
  );
  updateExitControlsState();
  updateExitButtonState();
}
function enableExitCustom() {
  const input = document.getElementById("exit-custom");
  document.querySelectorAll(".exit-panel .pct-btn").forEach(b =>
    b.classList.toggle("active", b.textContent === "Custom")
  );
  input.disabled = false;
  input.value = "0";
  exitPct = 0;
  updateExitControlsState();
  updateExitButtonState();
  input.focus();
}

// ── SSE: live stream from server ──
function connectStream() {
  const es = new EventSource("/api/stream");

  es.onmessage = (e) => {
    try {
      const d = JSON.parse(e.data);
      lastData = d;
      const newInFlight = Boolean(d.entry_inflight);
      const newPosActive = Boolean(d.position_active);
      _checkTradeNotifications(newInFlight, newPosActive);
      entryInFlight = newInFlight;
      positionActive = newPosActive;
      // manualSellOverride removed
      manualBuyOverride = Boolean(d.manual_buy_override);
      // disciplineNeutralized removed
      // pendingSell removed
      serverDisconnected = false;
      renderHeader(d);
      renderFlow(d);
      renderWsPills(d);
      renderBrokerBP(d);
      renderBalances(d);
      syncBrokerControls(d);
      syncEntryDirectionFromSignal(d);
      renderBestOption(d);
      updateExecuteButton(d);
      updateStreamDot(d.stream_status);
      renderExitEngine(d.exit_engine);
      renderManualOverrides();
      renderPendingBuys(d.pending_buys);
      // renderPendingSells removed
      updateExitControlsState();
      updateExitButtonState();
    } catch (err) {}
  };

  es.onerror = () => {
    updateStreamDot("error");
    _setDisconnectedState();
    setTimeout(connectStream, 3000);
    es.close();
  };
}

function _escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function syncEntryDirectionFromSignal(d) {
  // Always pick the option matching the user's LOCAL direction choice.
  // Both best_long and best_short are pre-computed server-side every tick.
  d.best = entryDirection === "short" ? (d.best_short || null) : (d.best_long || null);
  d.direction = entryDirection;
}

// ── Render header bar ──
function renderHeader(d) {
  // TSLA price
  const tslaEl = document.getElementById("hdr-tsla");
  tslaEl.textContent = d.tsla_mid ? `TSLA $${d.tsla_mid.toFixed(2)}` : "TSLA —";

  const gapEl = document.getElementById("hdr-gap");
  if (gapEl) {
    if (d.gap_pct !== null && d.gap_pct !== undefined) {
      gapEl.textContent = `${d.gap_pct >= 0 ? "+" : ""}${d.gap_pct}%`;
      gapEl.className = "header-gap " + (d.gap_pct >= 0 ? "positive" : "negative");
    } else {
      gapEl.textContent = "";
    }
  }

  // (Top-of-page issue banners are populated by _pollIssuesBanners in
  // header.html — no per-issue logic here. The SSE feed only owns the
  // header price/gap/source data.)

  const expEl = document.getElementById("hdr-exp");
  if (expEl) {
    expEl.textContent = d.expiration || "";
  }

  const timeEl = document.getElementById("hdr-time");
  const windowTag = document.getElementById("hdr-window");
  if (timeEl) {
    timeEl.textContent = `${d.time_et} ET`;
  }
  if (windowTag) {
    windowTag.className = "header-tag " + (d.in_window ? "tag-on" : "tag-off");
  }

  const tradeVal = document.getElementById("hdr-trade-val");
  const tradeTag = document.getElementById("hdr-trade");
  if (tradeVal) {
    tradeVal.textContent = !d.traded_today ? "Available" : "Used";
  }
  if (tradeTag) {
    tradeTag.className = "header-tag " + (!d.traded_today ? "tag-on" : "tag-off");
  }

  const dayPnl = Number(d.total_today_pnl || 0);
  const dayPnlVal = document.getElementById("hdr-day-pnl-val");
  const pctVal = document.getElementById("hdr-pct-val");
  const summaryTag = document.getElementById("hdr-summary");
  if (dayPnlVal && pctVal && summaryTag) {
    dayPnlVal.textContent = _maskValue(`${dayPnl > 0 ? "+" : ""}${_fmtMoney(dayPnl)}`);
    const pct = Number(d.total_today_change_pct || 0);
    pctVal.textContent = _maskValue(`${pct > 0 ? "+" : ""}${pct.toFixed(2)}%`);
    summaryTag.className = "header-summary " + (dayPnl > 0 ? "summary-green" : dayPnl < 0 ? "summary-red" : "summary-flat");
    summaryTag.classList.toggle("hidden-values", summaryHidden);
  }

  const portfolioVal = document.getElementById("hdr-portfolio-val");
  if (portfolioVal) {
    portfolioVal.textContent = _maskValue(_fmtMoney(d.total_portfolio_value || 0));
  }
}

// ── Render WS status pills ──
function renderWsPills(d) {
  const map = {
    "ws-sip":  d.stock_stream_status   || "starting",
    "ws-opra": d.option_stream_status  || "starting",
    "ws-trd":  d.trading_stream_status || "starting",
  };
  for (const [id, status] of Object.entries(map)) {
    const el = document.getElementById(id);
    if (!el) continue;
    // "polling" = WS live but no tick in last 1.5s → amber (not gray)
    // "connected" = TradingStream WS open and healthy → green
    el.className = "ws-pill ws-" + (
      status === "live"      ? "live"      :
      status === "connected" ? "live"      :
      status === "polling"   ? "connected" :
      status === "error"     ? "error"     :
      status === "blocked"   ? "error"     : "starting"
    );
  }
}

function _controlLabelFromPct(pct) {
  const n = Number(pct ?? 50);
  if (n >= 90) return { text: `Extreme Bull (${n}%)`, tone: "positive" };
  if (n >= 70) return { text: `Strong Bull (${n}%)`, tone: "positive" };
  if (n >= 55) return { text: `Bull (${n}%)`, tone: "positive" };
  if (n <= 10) return { text: `Extreme Bear (${100 - n}%)`, tone: "negative" };
  if (n <= 30) return { text: `Strong Bear (${100 - n}%)`, tone: "negative" };
  if (n <= 45) return { text: `Bear (${100 - n}%)`, tone: "negative" };
  return { text: `Mixed (${n}%)`, tone: "warning" };
}

function _marketStateLabel(source, total) {
  if (source.state) {
    const hasVolume = String(source.state).includes("(");
    const vol = source.marketVolume || (total > 0 ? _fmtVol(total) : "—");
    return {
      text: hasVolume ? source.state : `${source.state} (${vol} volume)`,
      tone: source.stateTone || "warning",
    };
  }
  const vol = source.marketVolume || (total > 0 ? _fmtVol(total) : "—");
  return { text: `Mixed (${vol} volume)`, tone: "warning" };
}

function _deriveMarketSignal(packet) {
  const flow = packet?.flow || {};
  const quality = packet?.entry_quality || {};
  const pct = Number(flow.pct ?? 50);
  const pctToday = Number(flow.pct_today ?? 50);
  const total = Number(flow.total ?? 0);
  const sessionRatio = Number(quality.session_volume_ratio ?? 1);
  const qualityLabel = String(quality.label || "mixed");
  const combinedPct = Math.max(0, Math.min(100, Math.round((pct * 0.7) + (pctToday * 0.3))));
  const control = _controlLabelFromPct(combinedPct);

  let stateText = `Mixed (${_fmtVol(total)} volume)`;
  let stateTone = "warning";
  if ((packet?.stock_stream_status || "starting") !== "live") {
    stateText = total > 0 ? `Closed (${_fmtVol(total)} volume)` : "Waiting (— volume)";
  } else if (qualityLabel === "aggressive") {
    stateText = `${sessionRatio >= 1.05 ? "Momentum" : "Trending"} (${_fmtVol(total)} volume)`;
    stateTone = control.tone;
  } else if (qualityLabel === "constructive") {
    stateText = `${sessionRatio >= 0.95 ? "Trending" : "Fading"} (${_fmtVol(total)} volume)`;
    stateTone = control.tone;
  } else if (qualityLabel === "fragile") {
    stateText = `${sessionRatio <= 0.85 ? "Thin" : "Fading"} (${_fmtVol(total)} volume)`;
  } else {
    stateText = `${sessionRatio <= 0.85 ? "Thin" : "Choppy"} (${_fmtVol(total)} volume)`;
  }

  let sentiment = { text: "Uncertain", tone: "warning" };
  if (qualityLabel === "aggressive") {
    sentiment = combinedPct >= 55 ? { text: "Greed", tone: "positive" } : { text: "Fear", tone: "negative" };
  } else if (qualityLabel === "constructive") {
    sentiment = combinedPct >= 55 ? { text: "Optimistic", tone: "positive" } : { text: "Cautious", tone: "negative" };
  }

  let modeLabel = "WARMING";
  let modeTone = "warning";
  if ((packet?.stock_stream_status || "starting") === "live") {
    modeLabel = "LIVE";
    modeTone = "live";
  } else if (total > 0) {
    modeLabel = "CLOSED";
  }

  return {
    ...flow,
    control: control.text,
    controlTone: control.tone,
    state: stateText.replace(/\s+\([^)]+\)$/, ""),
    stateTone,
    sentiment: sentiment.text,
    sentimentTone: sentiment.tone,
    marketVolume: _fmtVol(total),
    modeLabel,
    modeTone,
  };
}

// ── Render TSLA volume flow bar ──
function renderFlow(packet) {
  const flow = packet?.flow || {};
  const source = flow.state ? flow : _deriveMarketSignal(packet);
  const pct   = Number(source.bullPct ?? source.pct ?? 50);
  const buy   = Number(source.buyVolume ?? source.buy ?? 0);
  const sell  = Number(source.sellVolume ?? source.sell ?? 0);
  const total = Number(source.totalVolume ?? source.total ?? 0);

  const fill     = document.getElementById("flow-fill");
  const buyEl    = document.getElementById("flow-buy-val");
  const sellEl   = document.getElementById("flow-sell-val");
  const pctEl    = document.getElementById("flow-pct-val");
  const marketStateEl = document.getElementById("market-state");
  const marketControlEl = document.getElementById("market-control");
  const marketSentimentEl = document.getElementById("market-sentiment");
  const marketModeTag = document.getElementById("market-mode-tag");

  if (fill) {
    fill.style.width = pct + "%";
    fill.className = "flow-fill" + (pct < 50 ? " bearish" : "");
  }
  if (buyEl)   buyEl.textContent   = buy  > 0 ? _fmtVol(buy)  + " buy"  : "—";
  if (sellEl)  sellEl.textContent  = sell > 0 ? _fmtVol(sell) + " sell" : "—";
  if (pctEl)   pctEl.textContent   = "";
  if (marketStateEl) {
    const marketState = _marketStateLabel(source, total);
    marketStateEl.textContent = marketState.text;
    marketStateEl.className = "sent-pill-val " + marketState.tone;
  }
  if (marketControlEl) {
    const control = source.control
      ? { text: source.control, tone: source.controlTone || "warning" }
      : _controlLabelFromPct(pct);
    marketControlEl.textContent = control.text;
    marketControlEl.className = "sent-pill-val " + control.tone;
  }
  if (marketSentimentEl) {
    marketSentimentEl.textContent = source.sentiment || "Uncertain";
    marketSentimentEl.className = "sent-pill-val " + (source.sentimentTone || "warning");
  }
  if (marketModeTag) {
    const modeTone = source.modeTone || "warning";
    marketModeTag.textContent = source.modeLabel || "WARMING";
    marketModeTag.className = "sent-preview-tag " + modeTone;
  }

  // L2 book pressure score
  const l2El = document.getElementById("l2-signal");
  if (l2El && packet.l2) {
    const l2 = packet.l2;
    if (!l2.best_bid || l2.bid_levels === 0) {
      l2El.textContent = "Offline";
      l2El.className = "sent-pill-val warning";
    } else {
      const p = l2.pressure || 0;
      const sign = p >= 0 ? "+" : "";
      const d = l2.pressure_details || {};
      // Find dominant factor
      let tag = "";
      if (d.absorption && Math.abs(d.absorption) > 30) {
        tag = d.absorption > 0 ? " ABS" : " ABS";
      } else if (d.walls && Math.abs(d.walls) > 30) {
        tag = d.walls > 0 ? " WALL" : " WALL";
      }
      if (p >= 40) {
        l2El.textContent = `${sign}${p.toFixed(0)}${tag} BUY`;
        l2El.className = "sent-pill-val positive";
      } else if (p <= -40) {
        l2El.textContent = `${sign}${p.toFixed(0)}${tag} SELL`;
        l2El.className = "sent-pill-val negative";
      } else if (p >= 15) {
        l2El.textContent = `${sign}${p.toFixed(0)}${tag}`;
        l2El.className = "sent-pill-val positive";
      } else if (p <= -15) {
        l2El.textContent = `${sign}${p.toFixed(0)}${tag}`;
        l2El.className = "sent-pill-val negative";
      } else {
        l2El.textContent = `${sign}${p.toFixed(0)}`;
        l2El.className = "sent-pill-val warning";
      }
    }
  } else if (l2El) {
    l2El.textContent = "Offline";
    l2El.className = "sent-pill-val warning";
  }

  // Day signal — live from regime engine (real-time, no waiting)
  const dayEl = document.getElementById("day-signal");
  if (dayEl && packet.day_signal) {
    const ds = packet.day_signal;
    // If algo classifier has run, show probability alongside live quality
    if (ds.chop_gated) {
      dayEl.textContent = "CHOPPY";
      dayEl.className = "sent-pill-val negative";
    } else if (ds.day_prob !== null && ds.day_prob > 0) {
      const prob = (ds.day_prob * 100).toFixed(0);
      dayEl.textContent = `${ds.live_quality} ${prob}%`;
      dayEl.className = "sent-pill-val " + (ds.live_tone || "warning");
    } else {
      dayEl.textContent = ds.live_quality || "Waiting";
      dayEl.className = "sent-pill-val " + (ds.live_tone || "warning");
    }
  }
}

function _fmtVol(v) {
  if (v >= 1_000_000) return (v / 1_000_000).toFixed(1) + "M";
  if (v >= 1_000)     return (v / 1_000).toFixed(1) + "K";
  return String(v);
}

function renderBrokerBP(d) {
}

function renderBalances(d) {
  const b = d.balances;
  if (!b) return;

  const paperVal = document.getElementById("hdr-paper-val");
  const paperChange = document.getElementById("hdr-paper-change");
  const manualVal = document.getElementById("hdr-manual-val");
  const m1Val = document.getElementById("hdr-m1-val");

  // Pool — current equity in cash mode (NetLiq), starting + today's pnl
  // in paper mode. Either way it reflects today's realized PnL live.
  if (paperVal) {
    paperVal.textContent = `$${(b.paper_total || 0).toLocaleString(undefined, {maximumFractionDigits:0})}`;
  }
  if (paperChange) {
    const pc = b.paper_change || 0;
    const ps = (b.paper_total || 0) - pc;
    if (pc !== 0 && ps > 0) {
      const pct = (pc / ps * 100).toFixed(2);
      paperChange.textContent = `${pc >= 0 ? '+' : ''}$${Math.abs(pc).toFixed(0)} (${pc >= 0 ? '+' : ''}${pct}%)`;
      paperChange.className = 'hdr-bal-change ' + (pc >= 0 ? 'positive' : 'negative');
    } else {
      paperChange.textContent = '';
    }
  }

  // Per-desk pill — shows ONE of three states:
  //   used == 0           → "—"           (haven't traded today)
  //   used > 0, no overdraft → "traded"   (within cap, plain color)
  //   overdraft > 0       → "−$X"          (over cap, red)
  // This is deployment / cap discipline, not PnL — closing the position
  // doesn't free the slot. See _get_header_balances in app.py.
  function _renderDeskPill(el, used, overdraft) {
    if (!el) return;
    if (overdraft > 0) {
      el.textContent = `−$${Math.round(overdraft).toLocaleString()}`;
      el.style.color = '#ff5252';
      el.title = `Over cap by $${overdraft.toFixed(2)}`;
    } else if (used > 0) {
      el.textContent = 'traded';
      el.style.color = '';
      el.title = `Capital deployed today: $${used.toFixed(2)} (within cap)`;
    } else {
      el.textContent = '—';
      el.style.color = '';
      el.title = '';
    }
  }
  _renderDeskPill(manualVal, b.manual_used || 0, b.manual_overdraft || 0);
  _renderDeskPill(m1Val,     b.model001_used || 0, b.model001_overdraft || 0);
}

// ── Render best option ──
function renderBestOption(d) {
  const el = document.getElementById("best-option");
  const best = d.best;
  let html = "";

  if (!best) {
    const waitingForOptions = (d.option_stream_status || "starting") !== "live";
    const msg = waitingForOptions
      ? "Waiting for option data"
      : (d.stream_status === "starting" ? "Streaming…" : "No option found");
    html += `<div class="best-loading">${_escapeHtml(msg)}</div>`;
    el.innerHTML = html;
    return;
  }

  const dirLabel = d.direction === "long" ? "CALL" : "PUT";
  const dirClass = d.direction === "long" ? "positive" : "negative";
  const brokerCt = best.contracts || best.contracts_broker || 0;
  const totalCt = best.total_contracts || 0;

  const aIcon = brokerCt > 0 ? '<span class="afford-ok">●</span>' : '<span class="afford-no">●</span>';
  const totalIcon = totalCt > 0 ? '<span class="afford-ok">●</span>' : '<span class="afford-no">●</span>';

  html += `<div class="option-main">`;
  html += `<div class="option-type ${dirClass}">${dirLabel} $${best.strike}</div>`;
  html += `<div class="option-symbol">${best.osi_symbol} · ${d.expiration || ""}</div>`;
  html += `</div>`;

  html += `<div class="option-quote-row">`;
  html += `<div class="quote-block"><span class="ql">BID</span><span class="qv">$${best.bid.toFixed(2)}</span></div>`;
  html += `<div class="quote-block"><span class="ql">ASK</span><span class="qv">$${best.ask.toFixed(2)}</span></div>`;
  html += `<div class="quote-block"><span class="ql">SPREAD</span><span class="qv">$${best.spread.toFixed(2)}</span></div>`;
  html += `</div>`;

  html += `<div class="option-greeks-row">`;
  html += `<div class="greek-block"><span class="gl">Δ</span><span class="gv">${best.delta ? best.delta.toFixed(3) : "—"}</span></div>`;
  html += `<div class="greek-block"><span class="gl">Γ</span><span class="gv">${best.gamma ? best.gamma.toFixed(4) : "—"}</span></div>`;
  html += `<div class="greek-block"><span class="gl">θ</span><span class="gv">${best.theta ? best.theta.toFixed(3) : "—"}</span></div>`;
  html += `<div class="greek-block"><span class="gl">SCORE</span><span class="gv accent">${best.score}</span></div>`;
  html += `</div>`;

  html += `<div class="afford-row">`;
  html += `<div class="afford-block">${aIcon}<span class="afford-label">IBKR</span><span class="afford-ct">${brokerCt} ct</span></div>`;
  html += `<div class="afford-block total">${totalIcon}<span class="afford-label">TOTAL</span><span class="afford-ct accent">${totalCt} ct</span></div>`;
  html += `</div>`;

  el.innerHTML = html;
}

function syncBrokerControls(d) {
  useBroker = Boolean(d.broker_available);
}

// ── Update execute button ──
function updateExecuteButton(d) {
  const btn = document.getElementById("btn-execute");
  const canEx = d.can_execute;

  if (d.entry_inflight) {
    btn.disabled = true;
    btn.classList.add("locked");
    btn.textContent = "ORDER WORKING";
    return;
  }

  if (d.position_active && !manualBuyOverride) {
    btn.disabled = true;
    btn.classList.add("locked");
    btn.textContent = "IN POSITION";
    return;
  }

  if (canEx) {
    btn.disabled = false;
    btn.classList.remove("locked");
    btn.textContent = d.direction === "short" ? "EXECUTE SHORT" : "EXECUTE LONG";
  } else {
    btn.disabled = true;
    btn.classList.add("locked");
    if ((d.position_pct || 0) <= 0) {
      btn.textContent = "SET SIZE";
    } else if (d.unattended_entry_block_reason && !manualBuyOverride) {
      btn.textContent = "UNATTENDED BLOCKED";
    } else if (!d.live_data_ready && !manualBuyOverride) {
      btn.textContent = "WAIT LIVE DATA";
    } else if (d.traded_today && !manualBuyOverride) {
      btn.textContent = "TRADED TODAY";
    } else if (!d.in_window && !manualBuyOverride) {
      btn.textContent = "OUTSIDE WINDOW";
    } else if (!d.best || d.best.total_contracts === 0) {
      btn.textContent = "CAN'T AFFORD";
    } else {
      btn.textContent = "NOT READY";
    }
  }
}

// ── Stream dot ──
function updateStreamDot(status) {
  const dot = document.getElementById("stream-dot");
  dot.className = "dot " + (
    status === "live" ? "live" :
    status === "polling" ? "polling" :
    status === "blocked" ? "error" :
    "dim"
  );
}

// ── Execute ──
async function submitEntry() {
  const btn = document.getElementById("btn-execute");
  btn.textContent = "FIRING…";
  btn.disabled = true;

  try {
    const res = await fetch("/api/entry", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        direction: entryDirection,
        position_pct: entryPct,
        use_broker: useBroker,
      }),
    });
    const data = await res.json();
    if (data.status === "working") {
      entryInFlight = true;
      btn.textContent = "ORDER WORKING";
      updateExitControlsState();
      updateExitButtonState();
      setTimeout(() => refreshPosition(), 150);
    } else if (data.status === "executed") {
      btn.textContent = "FILLED";
      setTimeout(() => refreshPosition(), 300);
    } else {
      btn.textContent = data.reason || "BLOCKED";
      setTimeout(() => updateExecuteButton(lastData || {}), 2000);
    }
  } catch (e) {
    btn.textContent = "ERROR";
    setTimeout(() => updateExecuteButton(lastData || {}), 2000);
  }
}

// ── Force exit ──
async function submitExit() {
  const btn = document.getElementById("btn-exit");
  btn.textContent = "CLOSING…";
  btn.disabled = true;
  try {
    await fetch("/api/exit", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ exit_pct: exitPct }),
    });
    refreshPosition();
  } catch (e) {}
  finally {
    updateExitControlsState();
    updateExitButtonState();
  }
}

// Sell override and discipline controls removed — exits fire automatically

// Buy override removed — one trade per day, no exceptions

function _currentTrancheState(trancheName) {
  const key = `tranche_${String(trancheName || "").toLowerCase()}`;
  return lastData?.exit_engine?.[key] || null;
}

// _pendingTrancheMeta and _formatPendingReason removed — no more pending sells

async function submitTrancheSell(trancheName) {
  const upper = String(trancheName || "").toUpperCase();
  const activeBtn = upper ? document.getElementById(`t${upper.toLowerCase()}-sell`) : null;
  const pendingNames = new Set(
    Array.isArray(pendingSell?.tranches)
      ? pendingSell.tranches.map((t) => String(t?.name || "").toUpperCase()).filter(Boolean)
      : []
  );
  const endpoint = pendingNames.has(upper) ? "/api/pending-sell/execute" : "/api/tranche-sell";
  if (activeBtn) {
    activeBtn.disabled = true;
    activeBtn.textContent = pendingNames.has(upper) ? "SELLING…" : "FORCING…";
  }
  try {
    const res = await fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tranche: upper || null }),
    });
    const data = await res.json();
    if (data.status === "executed") {
      pendingSell = data.pending_sell || null;
      refreshPosition();
    }
  } catch (e) {
  } finally {
    renderManualOverrides();
    updateExitButtonState();
  }
}

function renderManualOverrides() {
  // Sell override removed — exits fire automatically
  const buyBtn = document.getElementById("btn-manual-buy-override");
  if (buyBtn) {
    buyBtn.textContent = `BUY OVERRIDE: ${manualBuyOverride ? "ON" : "OFF"}`;
    buyBtn.classList.toggle("active", manualBuyOverride);
  }
  updateExitControlsState();
  updateExitButtonState();
}

function updateExitControlsState() {
  const controls = document.getElementById("exit-size-controls");
  const input = document.getElementById("exit-custom");
  const buttons = document.querySelectorAll(".exit-panel .pct-btn");
  if (!controls || !input) return;

  const customActive = Array.from(buttons).some(
    (b) => b.classList.contains("active") && b.textContent.trim() === "Custom"
  );

  const locked = !positionActive || entryInFlight;
  controls.classList.toggle("locked-controls", locked);
  buttons.forEach((b) => {
    b.disabled = locked;
  });
  input.disabled = locked || !customActive;
}

function updateExitButtonState() {
  const btn = document.getElementById("btn-exit");
  if (!btn) return;

  if (serverDisconnected) {
    btn.disabled = true;
    btn.classList.add("locked");
    btn.textContent = "SERVER DOWN";
    return;
  }

  if (entryInFlight) {
    btn.disabled = true;
    btn.classList.add("locked");
    btn.textContent = "ENTRY WORKING";
    return;
  }

  if (!positionActive) {
    btn.disabled = true;
    btn.classList.add("locked");
    btn.textContent = "NO POSITION";
    return;
  }

  if (exitPct <= 0) {
    btn.disabled = true;
    btn.classList.add("locked");
    btn.textContent = "SET EXIT SIZE";
    return;
  }

  btn.disabled = false;
  btn.classList.remove("locked");
  btn.textContent = "FORCE EXIT";
}

// ── Position poll ──
async function refreshPosition() {
  try {
    const p = await (await fetch("/api/position")).json();
    serverDisconnected = false;
    if (p.exit_engine) {
      lastData = { ...(lastData || {}), exit_engine: p.exit_engine };
      renderExitEngine(p.exit_engine);
    }
    positionActive = Boolean(p.active);
    entryInFlight = Boolean(p.entry_inflight);
    manualSellOverride = Boolean(p.manual_sell_override ?? p.manual_override);
    manualBuyOverride = Boolean(p.manual_buy_override);
    disciplineNeutralized = Boolean(p.discipline_neutralized);
    pendingSell = p.pending_sell || null;
    document.getElementById("st-option").textContent = p.option_symbol || "—";
    document.getElementById("st-direction").textContent = p.direction ? p.direction.toUpperCase() : "—";
    document.getElementById("st-avg").textContent = p.avg_price ? "$" + p.avg_price.toFixed(2) : "—";
    document.getElementById("st-be").textContent = p.breakeven ? "$" + p.breakeven.toFixed(2) : "—";
    const pnlEl = document.getElementById("st-pnl");
    if (p.active) {
      pnlEl.textContent = (p.pnl_pct >= 0 ? "+" : "") + p.pnl_pct.toFixed(2) + "%";
      pnlEl.className = "stat-value " + (p.pnl_pct >= 0 ? "positive" : "negative");
    } else {
      pnlEl.textContent = "—";
      pnlEl.className = "stat-value";
    }
    const totalCts = (p.contracts_broker || p.contracts || 0);
    document.getElementById("st-contracts").textContent = totalCts > 0 ? `${totalCts}` : "—";

    // Lock/unlock exit controls based on position
    renderManualOverrides();
    renderPendingBuys(p.pending_buys);
    renderPendingSells(p.pending_sells);
    updateExitControlsState();
    updateExitButtonState();
  } catch (e) {
    _setDisconnectedState();
  }
}

// ── Render exit engine ──
const REGIME_CLASSES = {
  STRONG_TREND: "regime-strong",
  TREND: "regime-trend",
  WEAKENING: "regime-weak",
  CHOPPY: "regime-choppy",
  ADVERSE: "regime-adverse",
};

// ── Pending Orders Panels (Buy & Sell) ──
const _PHASE_LABELS = {
  mid: "MID",
  ladder_1: "STEP 2",
  ladder_2: "STEP 3",
  aggressive: "AGGRESSIVE",
  near_aggressive: "NEAR AGG",
};

function _renderOrderCard(o) {
  const status = o.status || "submitted";
  const step = o.step || 0;
  const totalSteps = o.total_steps || 0;
  const broker = (o.broker || "").toUpperCase();
  const phase = _PHASE_LABELS[o.phase] || o.phase || "";
  const price = o.price || 0;
  const bid = o.bid || 0;
  const ask = o.ask || 0;
  const qty = o.qty || 0;
  const reason = o.rejection_reason || "";

  // Status class
  const statusClass =
    status === "filled" ? "po-filled" :
    status === "pending" ? "po-pending" :
    status === "unconfirmed" ? "po-unconfirmed" :
    status === "rejected" || status === "failed" ? "po-failed" :
    "po-working";

  // Elapsed time
  const elapsed = o.updated_at && o.started_at
    ? Math.round(o.updated_at - o.started_at) : 0;
  const timeStr = status === "negotiating" || status === "submitted" || status === "unconfirmed"
    ? `${elapsed}s` : "";

  // Progress bar width
  const progressPct = totalSteps > 0 ? Math.round((step / totalSteps) * 100) : 0;

  // Status label
  let statusLabel = status.toUpperCase();
  if (status === "negotiating" && step > 0) {
    statusLabel = `NEGOTIATING ${step}/${totalSteps}`;
  } else if (status === "submitted") {
    statusLabel = "PLACED";
  } else if (status === "pending") {
    statusLabel = "PENDING FILL";
  }

  let html = `<div class="po-card ${statusClass}">`;

  // Top row: broker + qty + status + time
  html += `<div class="po-card-top">`;
  html += `<span class="po-broker-tag">${broker}</span>`;
  html += `<span class="po-qty-tag">${qty} ct</span>`;
  html += `<span class="po-status-tag">${statusLabel}</span>`;
  if (timeStr) html += `<span class="po-time-tag">${timeStr}</span>`;
  html += `</div>`;

  // Progress bar
  if (status === "negotiating" || status === "submitted") {
    html += `<div class="po-progress-track">`;
    html += `<div class="po-progress-fill" style="width:${progressPct}%"></div>`;
    html += `</div>`;
  }

  // Price detail row: phase + price vs bid/ask
  html += `<div class="po-card-detail">`;
  if (phase) {
    html += `<span class="po-phase-tag">${phase}</span>`;
  }
  html += `<span class="po-price-tag">@ $${price.toFixed(2)}</span>`;
  if (bid > 0 && ask > 0) {
    html += `<span class="po-spread-tag">BID $${bid.toFixed(2)} / ASK $${ask.toFixed(2)}</span>`;
  }
  html += `</div>`;

  // Rejection reason
  if (reason && (status === "rejected" || status === "failed")) {
    html += `<div class="po-rejection">${reason}</div>`;
  }

  html += `</div>`;
  return html;
}

function renderPendingBuys(orders) {
  const list = document.getElementById("pending-buys-list");
  if (!list) return;
  if (!orders || orders.length === 0) {
    list.innerHTML = `<div class="pending-empty">No active orders</div>`;
    return;
  }
  list.innerHTML = orders.map(_renderOrderCard).join("");
}

function renderPendingSells(orders) {
  // No more pending sells UI — exits fire automatically
}

function renderExitEngine(ex) {
  const regimeVal = document.getElementById("regime-val");
  const regimeScore = document.getElementById("regime-score");
  const exitPnl = document.getElementById("exit-pnl");
  const exitMaxPnl = document.getElementById("exit-max-pnl");
  const exitFloor = document.getElementById("exit-floor");
  const exitTime = document.getElementById("exit-time");

  if (!ex) {

    regimeVal.textContent = "—";
    regimeVal.className = "regime-value";
    regimeScore.textContent = "";
    exitPnl.textContent = "—";
    exitPnl.className = "exit-stat-val";
    exitMaxPnl.textContent = "—";
    exitFloor.textContent = "—";
    exitTime.textContent = "—";
    renderTranche("ta", null);
    renderTranche("tb", null);
    renderTranche("tc", null);
    return;
  }

  // Regime
  regimeVal.textContent = ex.regime.replace("_", " ");
  regimeVal.className = "regime-value " + (REGIME_CLASSES[ex.regime] || "");
  regimeScore.textContent = ex.regime_score.toFixed(3);

  // P&L
  exitPnl.textContent = (ex.pnl_pct >= 0 ? "+" : "") + ex.pnl_pct.toFixed(1) + "%";
  exitPnl.className = "exit-stat-val " + (ex.pnl_pct >= 0 ? "positive" : "negative");

  exitMaxPnl.textContent = "+" + ex.max_pnl_pct.toFixed(1) + "%";
  exitMaxPnl.className = "exit-stat-val positive";

  exitFloor.textContent = ex.hard_floor_pct.toFixed(0) + "%";
  exitFloor.className = "exit-stat-val negative";

  // Time in trade
  const secs = Math.floor(ex.time_in_trade_s);
  const mins = Math.floor(secs / 60);
  const s = secs % 60;
  exitTime.textContent = `${mins}:${s.toString().padStart(2, "0")}`;
  if (ex.time_tightening !== "normal") {
    exitTime.className = "exit-stat-val negative";
  } else {
    exitTime.className = "exit-stat-val";
  }

  // Tranches
  renderTranche("ta", ex.tranche_a, ex.trail_a_pct, ex.hard_floor_pct);
  renderTranche("tb", ex.tranche_b, ex.trail_b_pct, ex.hard_floor_pct);
}

function _isSoldExit(t) {
  const reason = String(t?.exit_reason || "").toLowerCase();
  return [
    "manual_override_approved_sell",
    "manual_override_discipline_sell",
    "manual_override_auto_flush",
    "manual_tranche_force_sell",
  ].includes(reason);
}

function renderTranche(prefix, t, trailPct, hardFloorPct) {
  const statusEl = document.getElementById(prefix + "-status");
  const trailEl = document.getElementById(prefix + "-trail");
  const pnlEl = document.getElementById(prefix + "-pnl");
  const trancheName = String(prefix || "").replace(/^t/, "").toUpperCase();
  const pendingMeta = _pendingTrancheMeta(trancheName);

  if (!t) {
    if (pnlEl) {
      pnlEl.textContent = "—";
      pnlEl.className = "tranche-pnl";
    }
    statusEl.textContent = "—";
    statusEl.className = "tranche-status";
    trailEl.textContent = "";
    trailEl.className = "tranche-trail";
    return;
  }
  const sold = _isSoldExit(t);
  const deferredPending = Boolean(pendingMeta) && !sold;
  if (t.status === "ACTIVE" || deferredPending) {
    const displayPnlPct = Number(
      t.display_pnl_pct !== undefined && t.display_pnl_pct !== null
        ? t.display_pnl_pct
        : (lastData?.exit_engine?.pnl_pct || 0)
    );
    if (pnlEl) {
      pnlEl.textContent = `${displayPnlPct >= 0 ? "+" : ""}${displayPnlPct.toFixed(1)}%`;
      pnlEl.className = "tranche-pnl " + (displayPnlPct >= 0 ? "positive" : "negative");
    }
    const contracts = Number(pendingMeta?.total_qty || t.contracts || 0);
    statusEl.textContent = `(${contracts} Ct)`;
    statusEl.className = "tranche-status active-tranche";
    const activeFloorPct = Number(
      pendingMeta?.override_floor_pct !== undefined && pendingMeta?.override_floor_pct !== null
        ? pendingMeta.override_floor_pct
        : (trailPct !== null && trailPct !== undefined ? trailPct : hardFloorPct)
    );
    const floorKind = String(
      pendingMeta?.override_floor_kind
        || (trailPct !== null && trailPct !== undefined ? "trail" : "stop")
    ).toLowerCase();
    if (!Number.isNaN(activeFloorPct)) {
      trailEl.textContent = `${floorKind} ${activeFloorPct >= 0 ? "+" : ""}${activeFloorPct.toFixed(1)}%`;
      trailEl.className = "tranche-trail " + (activeFloorPct >= 0 ? "positive" : "negative");
    } else {
      const floor = Number(hardFloorPct || 0);
      trailEl.textContent = `stop ${floor >= 0 ? "+" : ""}${floor.toFixed(1)}%`;
      trailEl.className = "tranche-trail " + (floor >= 0 ? "positive" : "negative");
    }
  } else {
    if (pnlEl) {
      const exitPnlPct = Number(
        t.exit_pnl_pct !== undefined && t.exit_pnl_pct !== null
          ? t.exit_pnl_pct
          : (t.display_pnl_pct !== undefined && t.display_pnl_pct !== null
            ? t.display_pnl_pct
            : NaN)
      );
      if (!Number.isNaN(exitPnlPct)) {
        pnlEl.textContent = `${exitPnlPct >= 0 ? "+" : ""}${exitPnlPct.toFixed(1)}%`;
        pnlEl.className = "tranche-pnl " + (exitPnlPct >= 0 ? "positive" : "negative");
      } else {
        pnlEl.textContent = "—";
        pnlEl.className = "tranche-pnl";
      }
    }
    statusEl.textContent = sold ? "SOLD" : "EXITED";
    statusEl.className = "tranche-status exited-tranche";
    trailEl.textContent = sold ? "sold" : (t.exit_reason || "");
    trailEl.className = "tranche-trail";
  }
}

setInterval(refreshPosition, 500);
refreshPosition();
connectStream();
