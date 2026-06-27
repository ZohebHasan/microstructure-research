// WebSocket transport — primary real-time channel.
//
// Replaces EventSource("/api/stream"). One WS connection, typed events,
// mutates a single `wsStore` object that keeps the same shape the old SSE
// payload had. Renderers consume `wsStore` unchanged.
//
// On every event:
//   1. mutate wsStore[<field>] from event.d
//   2. record ts → latency overlay
//   3. fire renderAll(wsStore)  (callback registered by the page)
//
// Reconnect: exponential backoff up to 10s. After 3 consecutive failures,
// the SSE fallback kicks in (kept silent unless WS recovers).
//
// Debug overlay: backtick (`) toggles. Shows last-tick latency, ws_rtt,
// event counts/sec by type.

// F35 fix (2026-05-14 audit): global HTML-escape helper available to
// every page that loads ws.js (every page). Use this anywhere you
// interpolate operator-/broker-controlled strings into innerHTML or
// inline onclick attributes.
window.mhEscape = window.mhEscape || function _mhEscape(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, function(c) {
    return ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;",
      '"': "&quot;", "'": "&#39;",
    })[c];
  });
};

(function() {
  "use strict";

  // ── Public store: mirrors the old SSE payload shape ──
  const wsStore = {};
  window.wsStore = wsStore;

  // Each event type → field in wsStore it populates. Renderers don't care
  // which event came in; they read the same fields they always did.
  function applyEvent(t, d) {
    switch (t) {
      case "quote":
        if (!d) break;
        wsStore.tsla_bid = d.bid;
        wsStore.tsla_ask = d.ask;
        wsStore.tsla_mid = d.mid;
        wsStore._quote_ts_src = d.ts_src;
        break;
      case "option_quote":
        // Per-OSI quote. Stored as a map so multiple subscribers can read.
        if (!d) break;
        wsStore.option_quotes = wsStore.option_quotes || {};
        wsStore.option_quotes[d.osi] = { bid: d.bid, ask: d.ask, mid: d.mid, ts_src: d.ts_src };
        // If this OSI matches the active best_long/short, mirror into
        // wsStore.best_long/best_short for renderers that read those.
        if (wsStore.best_long && wsStore.best_long.osi_symbol === d.osi) {
          wsStore.best_long.bid = d.bid;
          wsStore.best_long.ask = d.ask;
          wsStore.best_long.mid = d.mid;
        }
        if (wsStore.best_short && wsStore.best_short.osi_symbol === d.osi) {
          wsStore.best_short.bid = d.bid;
          wsStore.best_short.ask = d.ask;
          wsStore.best_short.mid = d.mid;
        }
        if (wsStore.position && wsStore.position.option_symbol === d.osi) {
          wsStore.position.current_price = d.mid;
        }
        break;
      case "position":
        // Server pushes full position object (active=false flattens it).
        if (d && d.active) {
          wsStore.position = d;
          wsStore.position_active = true;
          wsStore.entry_inflight = false;
          // Mirror legacy field names some renderers still read.
          wsStore.option_symbol = d.option_symbol;
          wsStore.option_pretty = d.option_pretty;
          wsStore.contracts_broker = d.qty;
          wsStore.avg_price = d.avg_price;
          wsStore.current_price = d.current_price;
          wsStore.breakeven = d.breakeven;
          wsStore.pnl_pct = d.unrealized_pnl_pct;
          wsStore.unrealized_pnl_dollar = d.unrealized_pnl_dollar;
        } else {
          wsStore.position = null;
          wsStore.position_active = false;
          wsStore.option_symbol = null;
          wsStore.contracts_broker = 0;
          wsStore.avg_price = 0;
          wsStore.current_price = 0;
          wsStore.pnl_pct = 0;
          wsStore.unrealized_pnl_dollar = 0;
        }
        break;
      case "account":
        wsStore.broker_bp = (d && d.broker_bp) || 0;
        wsStore.total_portfolio_value = (d && d.portfolio_value) || 0;
        wsStore.total_today_pnl = (d && d.today_pnl) || 0;
        wsStore.total_today_change_pct = (d && d.today_change_pct) || 0;
        break;
      case "system":
        if (!d) break;
        wsStore.stream_status = d.stock_stream_status === "live" ? "live" : d.stock_stream_status;
        wsStore.stock_stream_status = d.stock_stream_status;
        wsStore.option_stream_status = d.option_stream_status;
        wsStore.trading_stream_status = d.trading_stream_status;
        wsStore.live_data_ready = d.live_data_ready;
        wsStore.tsla_halted = d.tsla_halted;
        wsStore.tsla_halt_reason = d.tsla_halt_reason;
        wsStore.luld_upper = d.luld_upper;
        wsStore.luld_lower = d.luld_lower;
        wsStore.time_et = d.time_et;
        wsStore.in_window = d.in_window;
        wsStore.traded_today = d.traded_today;
        wsStore.daily_locked = d.daily_locked;
        wsStore.daily_lock_reason = d.daily_lock_reason;
        wsStore.prev_close = d.prev_close;
        wsStore.gap_pct = d.gap_pct;
        wsStore.expiration = d.expiration;
        wsStore.last_tick = d.last_tick;
        wsStore.mode = d.mode;
        break;
      case "balances":
        wsStore.balances = d;
        break;
      case "flow":
        wsStore.flow = d;
        wsStore.market_signal = d;
        break;
      case "regime":
        wsStore.regime = d;
        break;
      case "exit_engine":
        wsStore.exit_engine = d;  // null when idle
        break;
      case "day_signal":
        wsStore.day_signal = d;
        break;
      case "best_long":
        wsStore.best_long = d;
        // Refresh `best` after each update — sync code handles direction.
        break;
      case "best_short":
        wsStore.best_short = d;
        break;
      case "entry_quality":
        wsStore.entry_quality = d;
        break;
      case "l2":
        wsStore.l2 = d;
        break;
      case "pending_orders":
        if (d) {
          wsStore.pending_orders = d.orders;
          wsStore.pending_buys = d.buys;
          wsStore.pending_sells = d.sells;
        }
        break;
      case "model001":
        wsStore.model001 = d;
        break;
      case "model001_full":
        wsStore.model001_full = d;
        break;
      case "model002_full":
        wsStore.model002_full = d;
        break;
      case "model001_halt":
        wsStore.model001_halt = d;
        break;
      case "model001_cascade":
        wsStore.model001_cascade = d;
        break;
      case "model001_cascade_debug":
        wsStore.model001_cascade_debug = d;
        break;
      case "system_status":
        wsStore.system_status = d;
        break;
      case "issues":
        wsStore.issues_data = d;
        break;
      case "alert":
        // Just record; UI subscribes via window event.
        try { window.dispatchEvent(new CustomEvent("ws:alert", { detail: d })); } catch (_) {}
        break;
      case "hello":
      case "heartbeat":
      case "pong":
        // Handled by the metrics block, not the store.
        break;
      default:
        // Unknown event type — record so we know.
        try { window.dispatchEvent(new CustomEvent("ws:unknown", { detail: { t: t, d: d } })); } catch (_) {}
    }
  }

  // ── Metrics for the debug overlay ──
  const metrics = {
    eventCounts: {},        // type → count this second
    lastSecondCounts: {},   // last completed second
    lastTickLatencyMs: 0,   // server_ts - client_now
    lastWsRttMs: 0,         // pong RTT
    connected: false,
    connectAttempts: 0,
    lastConnectAt: 0,
    lastEventAt: 0,
    sseFallbackActive: false,
  };
  setInterval(function() {
    metrics.lastSecondCounts = metrics.eventCounts;
    metrics.eventCounts = {};
  }, 1000);
  window.wsMetrics = metrics;

  // ── Render callbacks (pages register one or more) ──
  // Multiple subscribers are supported because the dashboard and
  // /model001 page both consume the same event stream.
  const renderCbs = [];
  function addRenderer(fn) { if (typeof fn === "function") renderCbs.push(fn); }
  function setRenderer(fn) { renderCbs.length = 0; addRenderer(fn); }
  function fireRenderers(store, t) {
    for (let i = 0; i < renderCbs.length; i++) {
      try { renderCbs[i](store, t); } catch (e) { /* keep others firing */ }
    }
  }

  // ── Connection ──
  let ws = null;
  let reconnectMs = 250;
  const MAX_RECONNECT_MS = 10000;
  let consecutiveFails = 0;
  let pingTimer = null;
  let sseFallback = null;

  function wsUrl() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    return proto + "//" + location.host + "/ws";
  }

  function connect() {
    metrics.connectAttempts++;
    try {
      ws = new WebSocket(wsUrl());
    } catch (e) {
      scheduleReconnect();
      return;
    }
    ws.onopen = function() {
      metrics.connected = true;
      metrics.lastConnectAt = Date.now();
      consecutiveFails = 0;
      reconnectMs = 250;
      stopSseFallback();
      startPing();
    };
    ws.onmessage = function(evt) {
      try {
        const env = JSON.parse(evt.data);
        const t = env.t;
        const ts = env.ts;
        const d = env.d;
        metrics.lastEventAt = Date.now();
        if (ts) metrics.lastTickLatencyMs = Math.max(0, Date.now() - ts);
        metrics.eventCounts[t] = (metrics.eventCounts[t] || 0) + 1;
        if (t === "pong" && d && d.client_ts) {
          metrics.lastWsRttMs = Math.max(0, Date.now() - d.client_ts);
          return;
        }
        applyEvent(t, d);
        fireRenderers(wsStore, t);
      } catch (e) {
        // bad frame, ignore
      }
    };
    ws.onclose = function() {
      metrics.connected = false;
      stopPing();
      consecutiveFails++;
      scheduleReconnect();
      if (consecutiveFails >= 3) startSseFallback();
    };
    ws.onerror = function() {
      try { ws.close(); } catch (_) {}
    };
  }

  function scheduleReconnect() {
    setTimeout(connect, reconnectMs);
    reconnectMs = Math.min(MAX_RECONNECT_MS, Math.floor(reconnectMs * 1.7));
  }

  function startPing() {
    stopPing();
    pingTimer = setInterval(function() {
      if (ws && ws.readyState === WebSocket.OPEN) {
        try {
          ws.send(JSON.stringify({ t: "ping", d: { client_ts: Date.now() } }));
        } catch (_) {}
      }
    }, 3000);
  }
  function stopPing() {
    if (pingTimer) { clearInterval(pingTimer); pingTimer = null; }
  }

  // ── SSE fallback (T1.5: retired) ──
  // /api/stream was the legacy parallel event pipeline. It was removed
  // because /ws is the primary transport and every modern browser
  // supports WebSocket. These stubs stay as no-ops so the existing
  // calls (`startSseFallback()` / `stopSseFallback()`) don't ReferenceError.
  function startSseFallback() {
    metrics.sseFallbackActive = false;
  }
  function stopSseFallback() {
    metrics.sseFallbackActive = false;
  }

  // ── Debug overlay (backtick toggle) ──
  let overlayEl = null;
  function toggleOverlay() {
    if (overlayEl) {
      overlayEl.remove();
      overlayEl = null;
      return;
    }
    overlayEl = document.createElement("div");
    overlayEl.id = "ws-overlay";
    overlayEl.style.cssText = [
      "position:fixed", "bottom:8px", "right:8px", "z-index:99999",
      "background:rgba(8,12,18,0.92)", "color:#9eebff", "font:11px/1.35 ui-monospace,monospace",
      "padding:8px 10px", "border:1px solid #2a4858", "border-radius:6px",
      "min-width:240px", "pointer-events:none",
    ].join(";");
    document.body.appendChild(overlayEl);
    const render = function() {
      if (!overlayEl) return;
      const cnt = metrics.lastSecondCounts;
      const types = Object.keys(cnt).sort();
      const lines = [];
      lines.push("<b>WS DEBUG</b> &nbsp;" + (metrics.connected ? "<span style='color:#5fff8e'>CONNECTED</span>" : "<span style='color:#ff7a7a'>DISCONNECTED</span>"));
      if (metrics.sseFallbackActive) lines.push("<span style='color:#ffd270'>SSE FALLBACK ACTIVE</span>");
      lines.push("tick latency: " + metrics.lastTickLatencyMs + "ms");
      lines.push("ws_rtt: " + metrics.lastWsRttMs + "ms");
      lines.push("reconnects: " + metrics.connectAttempts);
      lines.push("events/sec:");
      if (types.length === 0) lines.push("&nbsp;&nbsp;(none)");
      for (const t of types) {
        lines.push("&nbsp;&nbsp;" + t + ": " + cnt[t]);
      }
      overlayEl.innerHTML = lines.join("<br>");
      requestAnimationFrame(render);
    };
    render();
  }
  document.addEventListener("keydown", function(e) {
    // Backtick (Backquote) on US keyboards. Ignore when typing in input.
    if (e.key !== "`") return;
    const tag = (e.target && e.target.tagName) || "";
    if (tag === "INPUT" || tag === "TEXTAREA") return;
    e.preventDefault();
    toggleOverlay();
  });

  // ── Public API ──
  // Idempotent connect — guard so app.js or any other caller can invoke
  // it without opening a second socket. The auto-bootstrap below kicks
  // it off once on script load so every page that includes ws.js gets a
  // live socket without needing app.js.
  let _connectStarted = false;
  function safeConnect() {
    if (_connectStarted) return;
    _connectStarted = true;
    connect();
  }
  window.WSClient = {
    connect: safeConnect,
    addRenderer: addRenderer,
    setRenderer: setRenderer,
    store: wsStore,
    metrics: metrics,
    toggleOverlay: toggleOverlay,
  };

  // ── Auto-bootstrap ──
  // Open the socket as soon as the script is parsed. ws.js is a shared
  // include across every authenticated page, so this makes the WS bus
  // universal — no page-specific bootstrap required.
  safeConnect();
})();
