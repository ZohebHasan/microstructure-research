// Shared trade drill-down — used from dashboard + accounting.
// Exposes window.openTradeDetail(model, trade_id) which mounts a modal,
// fetches /api/trade/{id}/detail, and renders summary + tick chart +
// pnl chart + event timeline.

(function () {
  let _tdMidChart = null;
  let _tdPnlChart = null;

  function fmtUSDLocal(n, signed) {
    if (n == null || isNaN(n)) return "—";
    const s = signed && n > 0 ? "+" : "";
    return s + "$" + Number(n).toLocaleString(undefined, {
      minimumFractionDigits: 2, maximumFractionDigits: 2,
    });
  }
  function fmtPctLocal(n, signed) {
    if (n == null || isNaN(n)) return "—";
    const s = signed && n > 0 ? "+" : "";
    return s + Number(n).toFixed(2) + "%";
  }
  function pnlClassLocal(n) {
    if (n == null || isNaN(n) || n === 0) return "pnl-zero";
    return n > 0 ? "pnl-pos" : "pnl-neg";
  }

  function ensureModal() {
    let modal = document.getElementById("td-modal");
    if (modal) return modal;
    modal = document.createElement("div");
    modal.id = "td-modal";
    modal.className = "td-modal";
    modal.style.display = "none";
    modal.innerHTML = `
      <div class="td-modal-body">
        <header class="td-modal-head">
          <h3 id="td-title">Trade detail</h3>
          <button class="td-close" id="td-close">×</button>
        </header>
        <section class="td-strip" id="td-strip"></section>
        <div class="td-body">
          <div class="td-chart-wrap">
            <div class="td-chart-title">Option mid · in-trade ticks</div>
            <div id="td-chart"></div>
            <div class="td-chart-title">P&amp;L % · running</div>
            <div id="td-pnl-chart"></div>
          </div>
          <div class="td-timeline-wrap">
            <div class="td-timeline-title">Event timeline</div>
            <div id="td-events"></div>
          </div>
        </div>
      </div>
    `;
    document.body.appendChild(modal);

    modal.addEventListener("click", (e) => {
      if (e.target.id === "td-modal") closeModal();
    });
    document.getElementById("td-close").addEventListener("click", closeModal);
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && modal.style.display === "") closeModal();
    });
    return modal;
  }

  function closeModal() {
    const m = document.getElementById("td-modal");
    if (m) m.style.display = "none";
    if (_tdMidChart) { _tdMidChart.remove(); _tdMidChart = null; }
    if (_tdPnlChart) { _tdPnlChart.remove(); _tdPnlChart = null; }
  }

  function renderStrip(trade) {
    const t = trade || {};
    const pnlClass = pnlClassLocal(t.pnl_dollar);
    return [
      ["model",      t.model || "—"],
      ["trade id",   t.trade_id ? `<span style="font-size:10px">${t.trade_id.slice(0, 14)}…</span>` : "—"],
      ["direction",  (t.direction || "").toUpperCase()],
      ["osi",        `<span style="font-size:10px">${t.option_symbol || "—"}</span>`],
      ["contracts",  t.entry_contracts || "—"],
      ["entry · exit", `$${(t.entry_price ?? 0).toFixed(2)} → $${(t.exit_price ?? 0).toFixed(2)}`],
      ["pnl $",      `<span class="${pnlClass}">${fmtUSDLocal(t.pnl_dollar, true)}</span>`],
      ["pnl %",      `<span class="${pnlClass}">${fmtPctLocal(t.pnl_pct, true)}</span>`],
      ["MFE %",      fmtPctLocal(t.mfe_pct, true)],
      ["MAE %",      fmtPctLocal(t.mae_pct, true)],
      ["time in trade", t.time_in_trade_s != null ? (t.time_in_trade_s / 60).toFixed(1) + "m" : "—"],
      ["exit reason", t.exit_reason || "—"],
    ].map(([label, val]) => `
      <div class="td-stat">
        <span class="td-stat-label">${label}</span>
        <span class="td-stat-val">${val}</span>
      </div>
    `).join("");
  }

  function renderEvents(events, trade) {
    if (!events || events.length === 0) {
      return `<div class="td-empty">No decision events recorded for this trade.</div>`;
    }
    // Sort chronologically
    const sorted = [...events].sort((a, b) =>
      (a.timestamp || "").localeCompare(b.timestamp || "")
    );
    return sorted.map(ev => {
      const t = ev.timestamp || "";
      const tShort = t.slice(11, 19);
      const type = ev.event_type || "—";
      const data = ev.data || {};
      const dataRows = Object.entries(data)
        .filter(([_, v]) => v !== null && v !== undefined && v !== "")
        .slice(0, 6)
        .map(([k, v]) => {
          let s = typeof v === "object" ? JSON.stringify(v) : String(v);
          if (s.length > 80) s = s.slice(0, 77) + "...";
          return `<div>${k}: ${escapeHtml(s)}</div>`;
        }).join("");
      return `<div class="td-event" data-type="${type}">
        <div class="td-event-time">${tShort}</div>
        <div class="td-event-body">
          <strong>${type.replace(/_/g, " ")}</strong>
          ${dataRows}
        </div>
      </div>`;
    }).join("");
  }

  function renderCharts(ticks, trade) {
    if (typeof LightweightCharts === "undefined") {
      document.getElementById("td-chart").innerHTML =
        `<div class="td-empty">Chart library unavailable.</div>`;
      document.getElementById("td-pnl-chart").innerHTML = "";
      return;
    }
    if (!ticks || ticks.length === 0) {
      document.getElementById("td-chart").innerHTML =
        `<div class="td-empty">No tick history for this trade.</div>`;
      document.getElementById("td-pnl-chart").innerHTML = "";
      return;
    }

    const opts = {
      layout: {
        background: { color: 'transparent' },
        textColor: '#a0a0b0',
        fontFamily: 'ui-monospace, SF Mono, Menlo, monospace',
        fontSize: 10,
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
        timeVisible: true, secondsVisible: false,
      },
      crosshair: { mode: 1 },
      handleScroll: { mouseWheel: false, pressedMouseMove: true },
      handleScale: { mouseWheel: false, pinch: true },
    };

    // Tick chart shows: option_mid as a line, with entry/exit markers
    const midEl = document.getElementById("td-chart");
    midEl.innerHTML = "";
    _tdMidChart = LightweightCharts.createChart(midEl, { ...opts, height: 200 });
    const midSeries = _tdMidChart.addLineSeries({
      color: '#4f9eff', lineWidth: 1.5,
    });
    // Build x-axis: use seconds_in_trade as unix-like time
    // For lightweight-charts we need time as unix seconds.
    const t0 = ticks[0]?.timestamp ? Math.floor(new Date(ticks[0].timestamp).getTime() / 1000) : 0;
    const midData = ticks.map((t, i) => {
      const ts = t.timestamp
        ? Math.floor(new Date(t.timestamp).getTime() / 1000)
        : (t0 + (t.seconds_in_trade || i));
      return { time: ts, value: t.option_mid };
    }).filter(p => p.value != null);
    midSeries.setData(midData);

    // Mark entry + exit prices as horizontal lines
    if (trade && trade.entry_price) {
      midSeries.createPriceLine({
        price: trade.entry_price, color: 'rgba(255,255,255,0.4)',
        lineWidth: 1, lineStyle: 2,
        title: 'entry',
      });
    }
    if (trade && trade.exit_price) {
      const exitColor = (trade.pnl_dollar || 0) >= 0 ? '#00e676' : '#ff4d6d';
      midSeries.createPriceLine({
        price: trade.exit_price, color: exitColor,
        lineWidth: 1, lineStyle: 2,
        title: 'exit',
      });
    }
    _tdMidChart.timeScale().fitContent();

    // P&L chart
    const pnlEl = document.getElementById("td-pnl-chart");
    pnlEl.innerHTML = "";
    _tdPnlChart = LightweightCharts.createChart(pnlEl, { ...opts, height: 200 });
    const pnlSeries = _tdPnlChart.addAreaSeries({
      lineColor: (trade?.pnl_dollar || 0) >= 0 ? '#00e676' : '#ff4d6d',
      topColor: (trade?.pnl_dollar || 0) >= 0
        ? 'rgba(0,230,118,0.18)' : 'rgba(255,77,109,0.18)',
      bottomColor: 'rgba(255,255,255,0)',
      lineWidth: 1.5,
    });
    const pnlData = ticks.map((t, i) => {
      const ts = t.timestamp
        ? Math.floor(new Date(t.timestamp).getTime() / 1000)
        : (t0 + (t.seconds_in_trade || i));
      return { time: ts, value: t.pnl_pct };
    }).filter(p => p.value != null);
    pnlSeries.setData(pnlData);

    // Zero-line marker for P&L
    pnlSeries.createPriceLine({
      price: 0, color: 'rgba(255,255,255,0.30)',
      lineWidth: 1, lineStyle: 2, title: '',
    });
    _tdPnlChart.timeScale().fitContent();
  }

  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, c => ({
      '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;',
    }[c]));
  }

  async function openTradeDetail(model, tradeId) {
    const modal = ensureModal();
    modal.style.display = "";
    document.getElementById("td-title").textContent = `Trade ${tradeId}`;
    document.getElementById("td-strip").innerHTML = `<div class="td-loading">loading…</div>`;
    document.getElementById("td-events").innerHTML = `<div class="td-loading">loading…</div>`;
    document.getElementById("td-chart").innerHTML = "";
    document.getElementById("td-pnl-chart").innerHTML = "";

    try {
      const d = await fetch(`/api/trade/${tradeId}/detail`, { cache: "no-store" })
        .then(r => r.json());
      if (d.error) {
        document.getElementById("td-strip").innerHTML =
          `<div class="td-empty">Trade not found.</div>`;
        return;
      }
      const trade = d.trade || {};
      document.getElementById("td-title").textContent =
        `${(trade.model || model || "").toUpperCase()} · ${(trade.direction || "").toUpperCase()} ${trade.option_symbol || ""}`;
      document.getElementById("td-strip").innerHTML = renderStrip(trade);
      document.getElementById("td-events").innerHTML = renderEvents(d.events, trade);
      renderCharts(d.ticks, trade);
    } catch (e) {
      document.getElementById("td-strip").innerHTML =
        `<div class="td-empty">Error loading: ${e}</div>`;
    }
  }

  window.openTradeDetail = openTradeDetail;
  window.closeTradeDetail = closeModal;
})();
