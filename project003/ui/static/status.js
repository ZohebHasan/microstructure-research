(function () {
  "use strict";

  const POLL_MS = 3000;

  function $(id) { return document.getElementById(id); }
  function setText(id, val) { const el = $(id); if (el) el.textContent = val; }
  function setPill(id, text, kind) {
    const el = $(id);
    if (!el) return;
    el.textContent = text;
    el.className = "pill " + (kind || "");
  }
  function fmtDuration(s) {
    if (!s && s !== 0) return "—";
    s = Math.floor(s);
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    const ss = s % 60;
    const parts = [];
    if (d) parts.push(d + "d");
    if (d || h) parts.push(h + "h");
    if (d || h || m) parts.push(m + "m");
    parts.push(ss + "s");
    return parts.join(" ");
  }
  function fmtMoney(v) {
    if (v === null || v === undefined) return "—";
    const n = Number(v);
    return "$" + n.toFixed(2);
  }
  function fmtPct(v) {
    if (v === null || v === undefined) return "—";
    const n = Number(v);
    return (n >= 0 ? "+" : "") + n.toFixed(2) + "%";
  }

  // Fed by the WS `system_status` event. Was an N-second GET poll; now
  // the server pushes the full status payload through the bus and the
  // page subscriber below invokes tick() on each frame.
  function tick() {
    const d = window.wsStore && window.wsStore.system_status;
    if (!d) {
      setPill("status-runtime-pill", "WAITING", "warn");
      setText("status-updated", "waiting for ws");
      return;
    }
    setText("status-updated", "updated " + new Date().toLocaleTimeString());

    // Runtime
    setPill("status-runtime-pill", "ONLINE", "ok");
    setText("status-time", d.time_et || "—");
    setText("status-day", d.weekday || "—");
    setText("status-uptime", fmtDuration(d.server_uptime_s));
    setText("status-pid", d.pid || "—");

    // IBKR gateway — PING + STATUS
    const ping = d.ibkr_ping_ms;
    const l2Age = d.l2_last_update_ago_s;
    const dataFresh = typeof l2Age === "number" && l2Age < 30;
    const pingText = (typeof ping === "number") ? ping.toFixed(2) + " ms" : "n/a";

    if (d.ibkr_connected && dataFresh) {
      setText("status-ibkr-ping", pingText + "  ·  ONLINE (data flowing)");
      setPill("status-ibkr-pill", "ONLINE", "ok");
    } else if (d.ibkr_connected) {
      setText("status-ibkr-ping", pingText + "  ·  STALE (no L2 data)");
      setPill("status-ibkr-pill", "STALE", "warn");
    } else {
      setText("status-ibkr-ping", "unreachable");
      setPill("status-ibkr-pill", "OFFLINE", "bad");
    }
    setText("status-ibkr-connected", d.ibkr_connected ? "yes" : "no");
    setText("status-stream", d.stream_status || "—");
    setText("status-last-tick", d.last_tick_time || "—");

    // Data feeds
    const stockOk = d.stock_stream_status === "live";
    const optOk = d.option_stream_status === "live";
    const l2Fresh = (d.l2_last_update_ago_s !== null && d.l2_last_update_ago_s < 30);
    const allLive = stockOk && optOk && l2Fresh;
    setPill("status-feeds-pill", allLive ? "LIVE" : (stockOk || optOk ? "PARTIAL" : "DOWN"),
            allLive ? "ok" : (stockOk || optOk ? "warn" : "bad"));
    setText("status-stock-stream", d.stock_stream_status || "—");
    setText("status-l2-stream", l2Fresh ? "live" : (d.l2_updates_total ? "stale" : "none"));
    setText("status-option-stream", d.option_stream_status || "—");
    setText("status-l2-count", (d.l2_updates_total ?? 0).toLocaleString());
    setText("status-l2-last",
      d.l2_last_update_ago_s === null || d.l2_last_update_ago_s === undefined ? "never"
        : d.l2_last_update_ago_s.toFixed(1) + "s ago");

    // TSLA
    setText("status-tsla-mid", d.tsla_mid ? fmtMoney(d.tsla_mid) : "—");
    if (d.tsla_bid && d.tsla_ask) {
      setText("status-tsla-ba", fmtMoney(d.tsla_bid) + " / " + fmtMoney(d.tsla_ask));
    } else setText("status-tsla-ba", "—");
    setText("status-prev-close", d.prev_close ? fmtMoney(d.prev_close) : "—");
    setText("status-gap", d.gap_pct !== null && d.gap_pct !== undefined ? fmtPct(d.gap_pct) : "—");

    if (d.tsla_mid && stockOk) {
      setPill("status-tsla-pill", "LIVE", "ok");
    } else if (d.tsla_mid) {
      setPill("status-tsla-pill", "STALE", "warn");
    } else {
      setPill("status-tsla-pill", "NO DATA", "bad");
    }

    // Option chain
    const chainOk = d.options_live_quotes > 0;
    setPill("status-chain-pill", chainOk ? "LIVE" : (d.options_subscribed > 0 ? "WAITING" : "EMPTY"),
            chainOk ? "ok" : (d.options_subscribed > 0 ? "warn" : "bad"));
    setText("status-exp", d.expiration || "—");
    setText("status-subs", d.options_subscribed ?? "—");
    setText("status-live-opts", d.options_live_quotes ?? "—");

    // Entry window
    if (d.in_entry_window) {
      setPill("status-window-pill", "OPEN", "ok");
      setText("status-window", "entry window is open");
      setText("status-window-mins", "now");
    } else if (d.minutes_to_entry_window !== null && d.minutes_to_entry_window !== undefined) {
      setPill("status-window-pill", "WAITING", "warn");
      setText("status-window", "pre-window");
      setText("status-window-mins", d.minutes_to_entry_window + " min");
    } else {
      setPill("status-window-pill", "CLOSED", "bad");
      setText("status-window", "window closed for today");
      setText("status-window-mins", "—");
    }

    // Model 001
    const m = d.model001 || {};
    if (m.error) {
      setPill("status-m1-pill", "ERROR", "bad");
    } else if (m.position_active) {
      setPill("status-m1-pill", "IN POSITION", "ok");
    } else if (m.entry_fired) {
      setPill("status-m1-pill", "ENTRY FIRED", "ok");
    } else if (m.session_started) {
      setPill("status-m1-pill", "SESSION ACTIVE", "ok");
    } else if (m.models_loaded) {
      setPill("status-m1-pill", "READY", "warn");
    } else {
      setPill("status-m1-pill", "NOT LOADED", "bad");
    }
    setText("status-m1-models", m.models_loaded ? "yes" : "no");
    setText("status-m1-paper", m.paper_mode ? "PAPER" : "LIVE");
    setText("status-m1-session", m.session_started ? "yes" : "no");
    setText("status-m1-entry", m.entry_fired ? "yes" : "no");
    setText("status-m1-position", m.position_active ? "yes" : "no");
    setText("status-m1-osi", m.active_osi || "—");
    // Prefer effective_bp (mode-aware: live BP in cash, compounding tracker
    // in paper). Fall back to paper_bp on older API responses.
    const bp = (m.effective_bp !== undefined && m.effective_bp !== null)
      ? m.effective_bp : m.paper_bp;
    setText("status-m1-bp", bp !== undefined ? fmtMoney(bp) : "—");

    const e = m.ensemble || {};
    const fmtProb = v => (v === null || v === undefined) ? "—" : Number(v).toFixed(3);
    setText("status-m1-v1", fmtProb(e.v1_proba));
    setText("status-m1-mega-l", fmtProb(e.mega_long_proba));
    setText("status-m1-mega-s", fmtProb(e.mega_short_proba));
    setText("status-m1-long-agree",
      (e.long_agree_count ?? 0) + " / " + (e.flex_need ?? 3));
    setText("status-m1-short-agree",
      (e.short_agree_count ?? 0) + " / " + (e.flex_need ?? 3));
    setText("status-m1-window",
      (e.flex_need ?? 3) + " / " + (e.flex_window ?? 7));
  }

  // ── Wire WS subscriber ──
  function _wire() {
    if (typeof window.WSClient === "undefined") {
      setTimeout(_wire, 50);
      return;
    }
    window.WSClient.addRenderer(function(store, t) {
      if (t === "system_status" || t === "hello" || t === "sse_fallback") {
        tick();
      }
    });
    if (window.WSClient && !window.WSClient.metrics.connected
        && window.WSClient.metrics.connectAttempts === 0) {
      window.WSClient.connect();
    }
  }
  _wire();
})();
