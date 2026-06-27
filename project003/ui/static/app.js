// ── State ──
let entryDirection = "long";
let entryPct = 0;   // user picks via 25/50/75/100/Custom buttons
let exitPct = 0;
let useBroker = true;
let lastData = null;
let positionActive = false;
let entryInFlight = false;
let manualBuyOverride = false;
let serverDisconnected = false;
let summaryHidden = false;

function __debug(msg) { console.error("[APP]", msg); }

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
  const wrap = document.getElementById("entry-custom-wrap");
  if (wrap) wrap.style.display = "none";
  const input = document.getElementById("entry-custom");
  if (input) { input.value = ""; input.disabled = true; }
  document.querySelectorAll("#entry-pct-row .pct-btn").forEach(b =>
    b.classList.toggle("active", parseInt(b.dataset.pct) === pct && b.dataset.pct !== "custom")
  );
  pushSettings();
}

function enableEntryCustomFromButton() {
  document.querySelectorAll("#entry-pct-row .pct-btn").forEach(b =>
    b.classList.toggle("active", b.dataset.pct === "custom")
  );
  const wrap = document.getElementById("entry-custom-wrap");
  if (wrap) wrap.style.display = "";
  enableEntryCustom();
}

// Render BUY % buttons adaptive to current max-affordable contracts.
// Same logic as exit buttons:
//   max=0 → no entry possible (0 buttons; the EXECUTE button stays locked)
//   max=1 → [100%]
//   max=2 → [50%, 100%]
//   max=3 → [33%, 67%, 100%]
//   max=4 → [25%, 50%, 75%, 100%]
//   max≥5 → [25%, 50%, 75%, 100%] + Custom
let _lastEntryMax = -1;
function renderEntryButtons(maxAffordable) {
  if (maxAffordable === _lastEntryMax) return;  // anti-flicker
  _lastEntryMax = maxAffordable;
  const row = document.getElementById("entry-pct-row");
  if (!row) return;
  const buttons = buildExitButtons(maxAffordable);   // same shape rules
  if (!buttons.length) {
    row.innerHTML = `<span style="font-size:11px; color:var(--q-fg-mute);">Insufficient buying power</span>`;
    const wrap = document.getElementById("entry-custom-wrap");
    if (wrap) wrap.style.display = "none";
    return;
  }
  let html = buttons.map(b => {
    const active = parseInt(b.pct) === entryPct ? " active" : "";
    return `<button class="pct-btn${active}" data-pct="${b.pct}" onclick="setEntryPct(${b.pct})">${b.label}</button>`;
  }).join("");
  if (maxAffordable >= 5) {
    html += `<button class="pct-btn" data-pct="custom" onclick="enableEntryCustomFromButton()">Custom</button>`;
  }
  row.innerHTML = html;
  // If our cached entryPct doesn't exist in this set, snap to the last button (highest %)
  const validPcts = buttons.map(b => b.pct);
  if (!validPcts.includes(entryPct) && entryPct !== 0) {
    entryPct = buttons[buttons.length - 1].pct;
    setEntryPct(entryPct);
  }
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

// ── Live stream: WebSocket primary, SSE fallback (managed by ws.js) ──
// Renderers below remain unchanged; they consume the same `d` shape that
// SSE used to push, only now mutated incrementally by WS events. ws.js
// owns the connection, store, observability overlay, and SSE fallback.
function connectStream() {
  if (typeof window.WSClient === "undefined") {
    // ws.js not yet loaded — defer one tick. Page boot order guarantees
    // ws.js is loaded before app.js, but be defensive.
    setTimeout(connectStream, 50);
    return;
  }
  window.WSClient.addRenderer(function(d, eventType) {
    try {
      lastData = d;
      const newInFlight = Boolean(d.entry_inflight);
      const newPosActive = Boolean(d.position_active);
      _checkTradeNotifications(newInFlight, newPosActive);
      entryInFlight = newInFlight;
      positionActive = newPosActive;
      manualBuyOverride = Boolean(d.manual_buy_override);
      serverDisconnected = false;
      // Re-render every relevant surface on every event. The renderers
      // themselves are cheap (DOM textContent / classList toggles). The
      // event-driven wire-up means each renderer runs only when its
      // upstream data actually changed, instead of 20×/sec regardless.
      renderHeader(d);
      renderFlow(d);
      renderWsPills(d);
      renderHeaderOptions(d);
      renderBrokerBP(d);
      renderBalances(d);
      syncBrokerControls(d);
      syncEntryDirectionFromSignal(d);
      renderBestOption(d);
      const _best = d.best || (d.direction === "short" ? d.best_short : d.best_long);
      const _maxAff = (_best && typeof _best.max_affordable_contracts === "number") ? _best.max_affordable_contracts : 0;
      renderEntryButtons(_maxAff);
      updateExecuteButton(d);
      updateStreamDot(d.stream_status);
      renderExitEngine(d.exit_engine);
      renderManualOverrides();
      renderPendingBuys(d.pending_buys);
      renderPendingSells(d.pending_sells);
      updateExitControlsState();
      updateExitButtonState();
    } catch (err) {
      __debug("render crash: " + (err && err.message ? err.message : err));
    }
  });
  window.WSClient.connect();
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

  // % change from yesterday's close — simple, always correct
  const gapEl = document.getElementById("hdr-gap");
  if (gapEl) {
    if (typeof d.gap_pct === "number") {
      gapEl.textContent = `${d.gap_pct >= 0 ? "+" : ""}${d.gap_pct}%`;
      gapEl.className = "header-gap " + (d.gap_pct >= 0 ? "positive" : "negative");
    } else {
      gapEl.textContent = "—";
      gapEl.className = "header-gap";
    }
  }

  // Clear overnight element — no longer used
  const overnightEl = document.getElementById("hdr-overnight");
  if (overnightEl) {
    overnightEl.textContent = "";
    overnightEl.className = "header-overnight";
  }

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

// ── Best call + put side-by-side in TSLA header ──
function renderHeaderOptions(d) {
  const call = d.best_long || null;
  const put = d.best_short || null;
  const fmtPrice = v => (v === null || v === undefined) ? "—" : "$" + Number(v).toFixed(2);
  const fmtDelta = v => (v === null || v === undefined) ? "—" : Number(v).toFixed(3);
  const fmtIv = v => (v === null || v === undefined) ? "—" : (Number(v) * 100).toFixed(1) + "%";
  const fmtSpread = v => (v === null || v === undefined) ? "—" : "$" + Number(v).toFixed(2);
  const setText = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };

  if (call) {
    setText("hdr-call-strike", "$" + Number(call.strike).toFixed(0));
    setText("hdr-call-bid", fmtPrice(call.bid));
    setText("hdr-call-ask", fmtPrice(call.ask));
    setText("hdr-call-delta", fmtDelta(call.delta));
    setText("hdr-call-iv", fmtIv(call.iv));
    setText("hdr-call-spread", fmtSpread(call.spread));
    setText("hdr-call-osi", call.osi_symbol || "");
  } else {
    ["strike","bid","ask","delta","iv","spread","osi"].forEach(k => setText("hdr-call-" + k, "—"));
  }

  if (put) {
    setText("hdr-put-strike", "$" + Number(put.strike).toFixed(0));
    setText("hdr-put-bid", fmtPrice(put.bid));
    setText("hdr-put-ask", fmtPrice(put.ask));
    setText("hdr-put-delta", fmtDelta(put.delta));
    setText("hdr-put-iv", fmtIv(put.iv));
    setText("hdr-put-spread", fmtSpread(put.spread));
    setText("hdr-put-osi", put.osi_symbol || "");
  } else {
    ["strike","bid","ask","delta","iv","spread","osi"].forEach(k => setText("hdr-put-" + k, "—"));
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

  // L2 order book strip
  if (packet.l2) {
    const l2 = packet.l2;
    const spreadEl = document.getElementById("l2-spread");
    const bidEl = document.getElementById("l2-bid-depth");
    const askEl = document.getElementById("l2-ask-depth");
    const imbFill = document.getElementById("l2-imb-fill");
    const pressEl = document.getElementById("l2-pressure");
    const wallCell = document.getElementById("l2-wall-cell");
    const wallEl = document.getElementById("l2-wall");

    if (spreadEl) {
      const bps = l2.spread_bps || 0;
      spreadEl.textContent = `$${(l2.spread || 0).toFixed(2)} (${bps.toFixed(0)}bp)`;
      spreadEl.className = "l2-val " + (bps <= 3 ? "positive" : bps <= 8 ? "" : "negative");
    }
    if (bidEl) {
      bidEl.textContent = `${(l2.bid_depth_5 || 0).toFixed(0)}`;
      bidEl.className = "l2-val positive";
    }
    if (askEl) {
      askEl.textContent = `${(l2.ask_depth_5 || 0).toFixed(0)}`;
      askEl.className = "l2-val negative";
    }
    if (imbFill) {
      const imb = l2.imbalance_5 || 0.5;
      imbFill.style.width = `${(imb * 100).toFixed(0)}%`;
    }
    if (pressEl) {
      const p = l2.pressure || 0;
      const sign = p >= 0 ? "+" : "";
      pressEl.textContent = `${sign}${p.toFixed(0)}`;
      pressEl.className = "l2-val " + (p > 15 ? "positive" : p < -15 ? "negative" : "");
    }
    if (wallCell && wallEl) {
      const d = l2.pressure_details || {};
      // bid_wall/ask_wall can be a number (legacy) or {price, size} object.
      const bidWallPx = d.bid_wall && typeof d.bid_wall === "object" ? d.bid_wall.price : d.bid_wall;
      const askWallPx = d.ask_wall && typeof d.ask_wall === "object" ? d.ask_wall.price : d.ask_wall;
      if (bidWallPx || askWallPx) {
        wallCell.style.display = "";
        if (bidWallPx) {
          wallEl.textContent = `$${Number(bidWallPx).toFixed(0)} BID`;
          wallEl.className = "l2-val positive";
        } else {
          wallEl.textContent = `$${Number(askWallPx).toFixed(0)} ASK`;
          wallEl.className = "l2-val negative";
        }
      } else {
        wallCell.style.display = "none";
      }
    }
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

  const fmt = v => `$${(v || 0).toLocaleString(undefined, {maximumFractionDigits:0})}`;
  const m1Val = document.getElementById("hdr-m1-val");
  const paperVal = document.getElementById("hdr-paper-val");
  const paperChange = document.getElementById("hdr-paper-change");

  // Pool — frozen morning allocation, doesn't move during the session.
  if (paperVal) paperVal.textContent = fmt(b.paper_total);
  if (paperChange) {
    const pc = b.paper_change || 0;
    const ps = b.paper_total - pc;
    if (pc !== 0 && ps > 0) {
      const pct = (pc / ps * 100).toFixed(2);
      paperChange.textContent = `${pc >= 0 ? '+' : ''}$${Math.abs(pc).toFixed(0)} (${pc >= 0 ? '+' : ''}${pct}%)`;
      paperChange.className = 'hdr-bal-change ' + (pc >= 0 ? 'positive' : 'negative');
    } else {
      paperChange.textContent = '';
    }
  }

  // Model 001's daily-cap pill — three states:
  //   used == 0          → "Available capital quota $X"  (X = 30% cap)
  //   used > 0, in cap   → "Model 001 traded"
  //   overdraft > 0      → "Model 001 −$X"               (over cap, red)
  // PnL doesn't enter this — it's pure cap-discipline display.
  function _renderDeskPill(el, used, cap, overdraft) {
    if (!el) return;
    if (overdraft > 0) {
      el.textContent = `Model 001 −$${Math.round(overdraft).toLocaleString()}`;
      el.style.color = '#ff5252';
      el.title = `Over cap by $${overdraft.toFixed(2)}`;
    } else if (used > 0) {
      el.textContent = 'Model 001 traded';
      el.style.color = '';
      el.title = `Capital deployed today: $${used.toFixed(2)} (within cap)`;
    } else {
      el.textContent = `Available capital quota $${Math.round(cap || 0).toLocaleString()}`;
      el.style.color = '';
      el.title = `Daily cap (30% of pool): $${(cap || 0).toFixed(2)}`;
    }
  }
  _renderDeskPill(m1Val, b.model001_used || 0, b.model001_cap || 0, b.model001_overdraft || 0);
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
  const totalCt = best.total_contracts || 0;
  const maxAff = (typeof best.max_affordable_contracts === "number")
    ? best.max_affordable_contracts : totalCt;
  const isActive = Boolean(d.position_active);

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
  html += `</div>`;

  // Affordance row — only show when there's actually buying power to act on.
  // Hides entirely when budget can't cover any contracts at the current price.
  if (maxAff > 0) {
    const label = isActive ? "ADD-ON" : "AFFORDABLE";
    html += `<div class="afford-row">`;
    html += `<div class="afford-block total"><span class="afford-ok">●</span><span class="afford-label">${label}</span><span class="afford-ct accent">${maxAff} ct</span></div>`;
    html += `</div>`;
  } else if (isActive) {
    html += `<div class="afford-row" style="font-size:11px; color:var(--q-fg-mute);">Position active · no add-on at current price</div>`;
  }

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

// F31 fix: submitEntry / submitExit / refreshPosition target routes
// that no longer exist (manual desk dismantled). These are kept as
// unreferenced stubs so any leftover button handlers wired in old
// templates short-circuit cleanly instead of hitting 404s. The
// 2 Hz refreshPosition interval that was firing on every page load
// has been removed at the bottom of this file.
//
// ── Execute (DEAD — manual entry removed) ──
async function submitEntry() {
  console.warn("[APP] submitEntry called but /api/entry is dead; ignoring");
  return;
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

// _pendingTrancheMeta, _formatPendingReason, submitTrancheSell removed —
// pending-sell subsystem fully retired; /api/pending-sell/execute +
// /api/tranche-sell no longer exist.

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
// T1.5: /api/position endpoint was removed. The WS pipeline (ws.js
// "position" event) now pushes the same payload to renderPosition()
// — so this function is a no-op. Callers that did `refreshPosition()`
// as a post-action nudge just rely on the next WS tick (~100-250ms).
async function refreshPosition() {
  return;
  // eslint-disable-next-line no-unreachable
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

    // Toggle the active-trade panel vs no-position state
    const activeEl = document.getElementById("manual-active");
    const noEl = document.getElementById("manual-no-position");
    const chip = document.getElementById("manual-trade-chip");
    if (p.active) {
      if (activeEl) activeEl.style.display = "";
      if (noEl) noEl.style.display = "none";
      if (chip) { chip.textContent = "Open"; chip.className = "q-chip q-on"; }
    } else {
      if (activeEl) activeEl.style.display = "none";
      if (noEl) noEl.style.display = "";
      if (chip) { chip.textContent = "None"; chip.className = "q-chip"; }
    }

    // Element updates (these IDs live inside #manual-active now)
    const setText = (id, t, cls) => {
      const el = document.getElementById(id);
      if (!el) return;
      el.textContent = t;
      if (cls) el.className = cls;
    };
    setText("st-option", p.option_pretty || p.option_symbol || "—");
    const dirEl = document.getElementById("st-direction");
    if (dirEl) {
      const d = (p.direction || "").toLowerCase();
      dirEl.textContent = d ? d.charAt(0).toUpperCase() + d.slice(1) : "—";
      dirEl.className = "q-tag " + (d === "long" ? "q-on" : d === "short" ? "q-down" : "");
    }
    setText("st-avg", p.avg_price ? "Entry $" + p.avg_price.toFixed(2) : "—");
    setText("st-be", p.breakeven ? "$" + p.breakeven.toFixed(2) : "—");
    setText("st-current", p.current_price ? "$" + p.current_price.toFixed(2) : "—");

    const pnlEl = document.getElementById("st-pnl");
    const pnlPctEl = document.getElementById("st-pnl-pct");
    if (p.active) {
      const pnlPct = Number(p.pnl_pct || 0);
      const sign = pnlPct >= 0 ? "+" : "";
      const cost = (p.avg_price || 0) * (p.contracts_broker || 0) * 100;
      const pnlDollar = cost * (pnlPct / 100.0);
      if (pnlEl) {
        pnlEl.textContent = (pnlDollar >= 0 ? "+$" : "-$") + Math.abs(pnlDollar).toFixed(2);
        pnlEl.style.color = pnlPct >= 0 ? "var(--q-up)" : "var(--q-down)";
      }
      if (pnlPctEl) {
        pnlPctEl.textContent = sign + pnlPct.toFixed(2) + "%";
        pnlPctEl.style.color = pnlPct >= 0 ? "var(--q-up)" : "var(--q-down)";
      }
    } else {
      if (pnlEl) { pnlEl.textContent = "—"; pnlEl.style.color = ""; }
      if (pnlPctEl) { pnlPctEl.textContent = "—"; pnlPctEl.style.color = ""; }
    }

    const totalCts = (p.contracts_broker || p.contracts || 0);
    setText("st-contracts", totalCts > 0 ? `${totalCts}` : "—");
    renderExitButtons(totalCts);

    renderManualOverrides();
    renderPendingBuys(p.pending_buys);
    renderPendingSells(p.pending_sells);
    renderStopLossChart(p);
    updateExitControlsState();
    updateExitButtonState();
  } catch (e) {
    _setDisconnectedState();
  }
}

// ── Stop-loss proximity chart ──
// Vertical bar showing current PnL relative to:
//   - hard stop floor (-50%)
//   - active trail floor (if engaged)
//   - peak (MFE)
//   - entry (0%)
// Computes a viewport that scales with MFE so a small +30% peak is visible
// just like a +500% moonshot. Floor color goes red when within 10pp;
// safety/danger band tints help with the at-a-glance read.
function renderStopLossChart(p) {
  const chart = document.getElementById("manual-stop-chart");
  if (!chart) return;
  const ex = (p && p.exit_engine) || (lastData && lastData.exit_engine) || null;
  const isActive = !!(p && p.active);

  // Compute fields with safe defaults
  const pnlPct  = isActive ? Number(p.pnl_pct || 0) : 0;
  const mfePct  = ex ? Number(ex.max_pnl_pct || 0) : 0;
  const trailA  = ex && ex.trail_a_pct != null ? Number(ex.trail_a_pct) : null;
  const hardPct = ex && ex.hard_floor_pct != null ? Number(ex.hard_floor_pct) : -50;
  // Active floor = whichever is higher (closer to 0) of trail and hard stop.
  let activeFloor = hardPct;
  let floorType = "hard stop";
  if (trailA != null && trailA > hardPct) {
    activeFloor = trailA;
    floorType = trailA >= 0 ? "trail (locks profit)" : "trail (below entry)";
  }

  // Viewport: scales with peak. min = activeFloor - 5, max = max(mfe + 10, 30)
  const viewMin = Math.min(activeFloor - 5, hardPct - 2);
  const viewMax = Math.max(mfePct + 10, pnlPct + 10, 30);
  const range = viewMax - viewMin || 1;
  const yPctFromTop = v => `${Math.max(0, Math.min(100, ((viewMax - v) / range) * 100))}%`;

  const set = (id, fn) => { const el = document.getElementById(id); if (el) fn(el); };

  if (!isActive) {
    // Reset state for no-position
    set("manual-floor-readout", el => { el.textContent = "—"; });
    set("manual-distance-to-floor", el => { el.textContent = "—"; });
    set("manual-floor-type", el => { el.textContent = "—"; });
    set("manual-chart-cursor", el => { el.style.top = "50%"; el.style.background = "var(--q-fg-mute)"; });
    set("manual-chart-cursor-label", el => { el.textContent = "—"; el.style.top = "50%"; });
    set("manual-chart-peak", el => { el.style.top = "8px"; });
    set("manual-chart-peak-label", el => { el.textContent = "—"; el.style.top = "8px"; });
    set("manual-chart-floor", el => { el.style.top = "calc(100% - 8px)"; });
    set("manual-chart-floor-label", el => { el.textContent = "—"; el.style.top = "calc(100% - 14px)"; });
    set("manual-chart-entry", el => { el.style.top = "50%"; });
    set("manual-chart-entry-label", el => { el.style.top = "calc(50% - 6px)"; });
    set("manual-chart-hardstop-label", el => { el.textContent = ""; });
    set("manual-chart-danger", el => { el.style.display = "none"; });
    set("manual-chart-safety", el => { el.style.display = "none"; });
    return;
  }

  // Position the markers
  set("manual-chart-entry", el => { el.style.top = yPctFromTop(0); });
  set("manual-chart-entry-label", el => { el.style.top = `calc(${yPctFromTop(0)} - 6px)`; });

  set("manual-chart-floor", el => { el.style.top = yPctFromTop(activeFloor); });
  set("manual-chart-floor-label", el => {
    el.textContent = `${activeFloor >= 0 ? "+" : ""}${activeFloor.toFixed(1)}%`;
    el.style.top = `calc(${yPctFromTop(activeFloor)} + 2px)`;
  });

  set("manual-chart-hardstop-label", el => {
    if (Math.abs(hardPct - activeFloor) > 0.5) {
      el.textContent = `${hardPct.toFixed(0)}%`;
      el.style.top = `calc(${yPctFromTop(hardPct)} - 6px)`;
      el.style.display = "";
    } else {
      el.textContent = "";
    }
  });

  set("manual-chart-peak", el => { el.style.top = yPctFromTop(mfePct); });
  set("manual-chart-peak-label", el => {
    el.textContent = mfePct > 0 ? `peak +${mfePct.toFixed(1)}%` : "";
    el.style.top = `calc(${yPctFromTop(mfePct)} - 12px)`;
  });

  // Cursor color: red if within 10pp of floor, green if positive PnL
  const distance = pnlPct - activeFloor;
  let cursorColor = "var(--q-fg)";
  if (distance <= 10) cursorColor = "var(--q-down)";
  else if (pnlPct >= 0) cursorColor = "var(--q-up)";
  set("manual-chart-cursor", el => {
    el.style.top = yPctFromTop(pnlPct);
    el.style.background = cursorColor;
    el.style.boxShadow = `0 0 0 1px ${cursorColor}`;
  });
  set("manual-chart-cursor-label", el => {
    el.textContent = `${pnlPct >= 0 ? "+" : ""}${pnlPct.toFixed(1)}%`;
    el.style.top = yPctFromTop(pnlPct);
    el.style.color = cursorColor;
  });

  // Danger band (between current and floor — only show when above floor)
  set("manual-chart-danger", el => {
    if (pnlPct > activeFloor) {
      const top = yPctFromTop(pnlPct);
      const bot = yPctFromTop(activeFloor);
      el.style.top = top;
      el.style.height = `calc(${bot} - ${top})`;
      el.style.display = "";
    } else {
      el.style.display = "none";
    }
  });

  // Safety band (between current and peak)
  set("manual-chart-safety", el => {
    if (mfePct > pnlPct) {
      const top = yPctFromTop(mfePct);
      const bot = yPctFromTop(pnlPct);
      el.style.top = top;
      el.style.height = `calc(${bot} - ${top})`;
      el.style.display = "";
    } else {
      el.style.display = "none";
    }
  });

  // Side readouts
  set("manual-floor-readout", el => {
    el.textContent = `floor ${activeFloor >= 0 ? "+" : ""}${activeFloor.toFixed(1)}%`;
  });
  set("manual-distance-to-floor", el => {
    el.textContent = `${distance >= 0 ? "+" : ""}${distance.toFixed(1)}pp`;
    el.style.color = distance <= 10 ? "var(--q-down)" : "var(--q-fg)";
  });
  set("manual-floor-type", el => {
    el.textContent = floorType;
    el.style.color = floorType.startsWith("trail") ? "var(--q-up)" : "var(--q-down)";
  });
}

// ── Exit flow (mirrors buy flow): pick % → acknowledge → click EXIT ──
// (exitPct is the existing module-level var declared at top of file)
let exitAcknowledged = false;

function buildExitButtons(N) {
  if (!N || N <= 0) return [];
  if (N === 1) return [{label: "100%", pct: 100, qty: 1, primary: true}];
  if (N === 2) return [
    {label: "50%",  pct: 50,  qty: 1},
    {label: "100%", pct: 100, qty: 2, primary: true},
  ];
  if (N === 3) return [
    {label: "33%",  pct: 33,  qty: 1},
    {label: "67%",  pct: 67,  qty: 2},
    {label: "100%", pct: 100, qty: 3, primary: true},
  ];
  if (N === 4) return [
    {label: "25%",  pct: 25,  qty: 1},
    {label: "50%",  pct: 50,  qty: 2},
    {label: "75%",  pct: 75,  qty: 3},
    {label: "100%", pct: 100, qty: 4, primary: true},
  ];
  // N ≥ 5 — standard % buttons, deduped by resolved qty
  const buttons = [];
  const seen = new Set();
  for (const pct of [25, 50, 75]) {
    const c = Math.max(1, Math.min(N, Math.round(N * pct / 100)));
    if (seen.has(c)) continue;
    seen.add(c);
    buttons.push({label: `${pct}%`, pct, qty: c});
  }
  if (!seen.has(N)) buttons.push({label: "100%", pct: 100, qty: N, primary: true});
  return buttons;
}

function setExitPct(pct) {
  exitPct = pct;
  const wrap = document.getElementById("exit-custom-wrap");
  if (wrap) wrap.style.display = "none";
  const input = document.getElementById("exit-custom");
  if (input) input.value = "";
  document.querySelectorAll("#exit-pct-row .pct-btn").forEach(b =>
    b.classList.toggle("active", parseInt(b.dataset.pct) === pct && b.dataset.pct !== "custom")
  );
  updateExitExecuteButton();
}

function enableExitCustom() {
  document.querySelectorAll("#exit-pct-row .pct-btn").forEach(b =>
    b.classList.toggle("active", b.dataset.pct === "custom")
  );
  const wrap = document.getElementById("exit-custom-wrap");
  if (wrap) wrap.style.display = "";
  const input = document.getElementById("exit-custom");
  if (input) { input.disabled = false; input.focus(); }
  exitPct = -1;  // sentinel meaning "use custom input"
  updateExitExecuteButton();
}

// Anti-flicker: cache last N + custom-vis state and skip re-render if unchanged
let _lastExitN = -1;
let _lastExitCustomVis = null;
function renderExitButtons(N) {
  window.__lastContractCount = N;
  if (N === _lastExitN) {
    updateExitExecuteButton();
    return;
  }
  _lastExitN = N;
  const row = document.getElementById("exit-pct-row");
  if (!row) return;
  const buttons = buildExitButtons(N);
  if (!buttons.length) {
    row.innerHTML = "";
    return;
  }
  let html = buttons.map(b => {
    const active = parseInt(b.pct) === exitPct ? " active" : "";
    return `<button class="pct-btn${active}" data-pct="${b.pct}" onclick="setExitPct(${b.pct})">${b.label}</button>`;
  }).join("");
  if (N >= 5) {
    html += `<button class="pct-btn" data-pct="custom" onclick="enableExitCustom()">Custom</button>`;
  }
  row.innerHTML = html;

  // If selected pct doesn't exist for this N, default to highest (100%)
  const validPcts = buttons.map(b => b.pct);
  if (exitPct > 0 && !validPcts.includes(exitPct)) {
    setExitPct(buttons[buttons.length - 1].pct);
  }
  updateExitExecuteButton();
}

function _resolveExitQty() {
  const N = window.__lastContractCount || 0;
  if (!N) return 0;
  if (exitPct === -1) {
    // Custom %
    const v = document.getElementById("exit-custom");
    const pct = parseFloat((v && v.value) || 0);
    if (!pct || pct < 1 || pct > 100) return 0;
    return Math.max(1, Math.min(N, Math.round(N * pct / 100)));
  }
  if (exitPct <= 0) return 0;
  return Math.max(1, Math.min(N, Math.round(N * exitPct / 100)));
}

function updateExitExecuteButton() {
  const btn = document.getElementById("btn-exit-execute");
  if (!btn) return;
  const qty = _resolveExitQty();
  const ready = qty > 0;
  btn.disabled = !ready;
  btn.classList.toggle("locked", !ready);
  if (qty > 0) {
    const N = window.__lastContractCount || 0;
    const pctLabel = (exitPct === -1)
      ? `${parseFloat(document.getElementById("exit-custom").value || 0)}%`
      : `${exitPct}%`;
    btn.textContent = `EXIT ${pctLabel} (${qty}/${N})`;
  } else {
    btn.textContent = "EXIT";
  }
}

async function submitExit() {
  const qty = _resolveExitQty();
  if (!qty) { _showToast("Pick a size first"); return; }
  const btn = document.getElementById("btn-exit-execute");
  if (btn) { btn.disabled = true; btn.textContent = "WORKING…"; }
  try {
    const r = await fetch("/api/exit", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ qty: qty }),
    });
    const d = await r.json().catch(() => ({}));
    if (d.status === "exit_working") {
      _showToast(`Exit ${d.qty || qty} working…`);
    } else if (d.status === "exit_executed" || d.status === "ok") {
      _showToast(`Exit submitted`);
    } else {
      _showToast(`Exit failed: ${d.reason || d.status || "unknown"}`);
    }
  } catch (e) {
    _showToast("Exit request error");
  } finally {
    refreshPosition();
    setTimeout(refreshPosition, 250);
    setTimeout(refreshPosition, 800);
    setTimeout(updateExitExecuteButton, 50);
  }
}

// Legacy aliases (in case anything still calls them)
function manualForceExit(pct)        { setExitPct(pct); }
function manualForceExitCustom()     { enableExitCustom(); }
function manualForceExitQty(qty, _l) { setExitPct(Math.round(100 * qty / (window.__lastContractCount || 1))); }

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

  // Elapsed time — always against wall clock so it ticks even when the
  // server isn't sending step updates (e.g. paper-mode market orders that
  // skip negotiation but take 1-3s to fill).
  const nowSec = Date.now() / 1000;
  const startedAt = o.started_at || nowSec;
  const elapsed = Math.max(0, Math.round(nowSec - startedAt));
  const isWorking = status === "negotiating" || status === "submitted" || status === "unconfirmed" || status === "pending";
  const timeStr = isWorking ? `${elapsed}s` : "";

  // Progress bar — explicit width when we have steps, indeterminate
  // (animated stripe) when we don't (paper-mode market orders).
  const progressPct = totalSteps > 0 ? Math.round((step / totalSteps) * 100) : 0;
  const progressIndeterminate = isWorking && totalSteps <= 0;

  // Status label
  let statusLabel = status.toUpperCase();
  if (status === "negotiating" && step > 0) {
    statusLabel = `NEGOTIATING ${step}/${totalSteps}`;
  } else if (status === "submitted") {
    statusLabel = "WORKING";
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
  if (isWorking) {
    if (progressIndeterminate) {
      html += `<div class="po-progress-track po-progress-indeterminate">`;
      html += `<div class="po-progress-fill"></div>`;
      html += `</div>`;
    } else {
      html += `<div class="po-progress-track">`;
      html += `<div class="po-progress-fill" style="width:${progressPct}%"></div>`;
      html += `</div>`;
    }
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
  const list = document.getElementById("pending-sells-list");
  if (!list) return;
  if (!orders || orders.length === 0) {
    list.innerHTML = `<div class="pending-empty">No active orders</div>`;
    return;
  }
  list.innerHTML = orders.map(_renderOrderCard).join("");
}

function renderExitEngine(ex) {
  // Tranche/regime UI removed — manual now shows just the option position
  // and force-exit row. Exit-engine state is still cached in lastData for
  // reference (e.g. _pendingTrancheMeta) but no panel renders from it.
}

// F31 fix (2026-05-14 audit): dead-route polling disabled. The
// /api/entry, /api/exit, and /api/position endpoints were removed when
// the manual desk was dismantled. The 2 Hz refreshPosition() poll was
// blowing 404s and exception logs every 500 ms. Keep connectStream()
// for the WS subscriber bindings (TSLA price, header pills) — those
// still work — but skip the dead polling loop.
connectStream();
