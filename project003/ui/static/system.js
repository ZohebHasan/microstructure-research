// System page — comprehensive snapshot, polled every 2s.

const POLL_MS = 2000;
let _bootTime = null;

function $(id) { return document.getElementById(id); }
function fmtUSD(n) {
  if (n == null || isNaN(n)) return "—";
  return "$" + Number(n).toLocaleString(undefined, {
    minimumFractionDigits: 2, maximumFractionDigits: 2,
  });
}
function fmtPct(n, signed) {
  if (n == null || isNaN(n)) return "—";
  const s = signed && n > 0 ? "+" : "";
  return s + Number(n).toFixed(2) + "%";
}
function pnlClass(n) {
  if (n == null || isNaN(n) || n === 0) return "pnl-zero";
  return n > 0 ? "pnl-pos" : "pnl-neg";
}
function fmtDuration(sec) {
  if (sec == null) return "—";
  if (sec < 60) return sec.toFixed(0) + "s";
  if (sec < 3600) return (sec / 60).toFixed(0) + "m";
  if (sec < 86400) return (sec / 3600).toFixed(1) + "h";
  return (sec / 86400).toFixed(1) + "d";
}

async function refresh() {
  let d;
  try {
    d = await fetch("/api/system/snapshot", { cache: "no-store" }).then(r => r.json());
  } catch (e) {
    console.error("snapshot failed", e);
    return;
  }
  if (_bootTime == null) _bootTime = Date.now();

  // Top strip
  $("s-time").textContent = d.time_et || "—";
  $("s-date").textContent = d.date_et || "—";

  // Uptime is "since this page started" since the API doesn't expose
  // the process boot time. Switch to API value if/when available.
  const uptime = (Date.now() - _bootTime) / 1000;
  $("s-uptime").textContent = fmtDuration(uptime);
  $("s-pid").textContent = "pid " + (d.process?.pid ?? "—");

  const streams = d.streams || {};
  if (streams.ibkr_connected) {
    $("s-ibkr").textContent = "online";
    $("s-ibkr").className = "dash-metric-val mono pnl-pos";
  } else {
    $("s-ibkr").textContent = "offline";
    $("s-ibkr").className = "dash-metric-val mono pnl-neg";
  }
  $("s-ibkr-sub").textContent = streams.ibkr_ping_ms != null
    ? streams.ibkr_ping_ms.toFixed(2) + "ms ping" : "—";

  const l2Age = streams.l2_last_update_ago_s;
  if (l2Age != null && l2Age < 30) {
    $("s-l2").textContent = "live";
    $("s-l2").className = "dash-metric-val mono pnl-pos";
  } else {
    $("s-l2").textContent = "stale";
    $("s-l2").className = "dash-metric-val mono pnl-neg";
  }
  $("s-l2-sub").textContent = l2Age != null
    ? l2Age.toFixed(1) + "s ago · " + (streams.l2_updates_total || 0) + " total" : "—";

  const mode = d.mode || {};
  $("s-mode").textContent = mode.live ? "cash" : "paper";
  $("s-mode").className = "dash-metric-val mono " + (mode.live ? "pnl-pos" : "");
  $("s-swap").textContent = mode.swap?.status === "swapping"
    ? "swapping… " + (mode.swap.target_mode || "")
    : "—";

  const issues = d.issues || {};
  const issueCount = (issues.issues || []).length;
  $("s-issues").textContent = issueCount;
  $("s-issues").className = "dash-metric-val mono " + (issueCount > 0 ? "pnl-neg" : "pnl-pos");
  $("s-issues-sub").textContent = issueCount === 0
    ? "all clear" : (issues.issues || []).filter(i => i.severity === "CRIT").length + " crit";

  const proc = d.process || {};
  const ramMb = proc.max_rss_kb ? (proc.max_rss_kb / 1024).toFixed(0) : "—";
  $("s-ram").textContent = ramMb;
  $("s-cpu").textContent = "cpu " + (proc.cpu_user_s != null
    ? proc.cpu_user_s.toFixed(1) + "s user" : "—");

  // Allocator
  const a = d.allocator || {};
  $("s-alloc-mode").textContent = a.paper_mode ? "PAPER" : "LIVE";
  $("s-alloc-budget").textContent = fmtUSD(a.session_budget);
  $("s-alloc-pool").textContent = fmtUSD(a.pool);
  $("s-alloc-unsettled").textContent = fmtUSD(a.unsettled_today);
  $("s-alloc-date").textContent = a.session_date || "—";
  const mig = $("s-alloc-mig");
  if (a.migration_alert) {
    mig.textContent = "⚠ MIGRATE TO MARGIN";
    mig.className = "mono pnl-neg";
  } else {
    mig.textContent = "below $40k threshold";
    mig.className = "mono";
  }

  const claims = a.claims || {};
  const claimsHTML = Object.keys(claims).length === 0
    ? `<div style="color: var(--dim); font-size: 11px;">no active claims</div>`
    : Object.entries(claims).map(([o, c]) => `
      <div class="sys-row"><span>${o}</span><span class="mono">${fmtUSD(c.dollars)} · ${c.contracts}ct · ${c.osi}</span></div>
    `).join("");
  $("s-alloc-claims").innerHTML = claimsHTML;

  const res = a.reservations || {};
  const resHTML = Object.keys(res).length === 0
    ? `<div style="color: var(--dim); font-size: 11px;">no reservations</div>`
    : Object.entries(res).map(([o, r]) => `
      <div class="sys-row"><span>${o}</span><span class="mono">${fmtUSD(r.dollars)} · expires ${r.expires_at.slice(11, 16)}</span></div>
    `).join("");
  $("s-alloc-res").innerHTML = resHTML;

  // OMS
  const oms = d.oms || {};
  $("s-oms-active").textContent = oms.active_total ?? "—";
  $("s-oms-states").textContent = Object.entries(oms.by_state || {})
    .map(([s, n]) => `${s}:${n}`).join(" · ") || "—";
  $("s-oms-owners").textContent = Object.entries(oms.by_owner || {})
    .map(([o, n]) => `${o}:${n}`).join(" · ") || "—";
  $("s-oms-sub").textContent = oms.active_total === 0
    ? "no working orders" : `${oms.active_total} working`;

  const orders = oms.active_orders || [];
  $("s-oms-orders").innerHTML = orders.length === 0
    ? `<tr><td colspan="7" class="dash-trades-empty">no active orders</td></tr>`
    : orders.map(o => `<tr>
        <td>${o.order_id}</td>
        <td>${o.owner}</td>
        <td>${o.intent}</td>
        <td>${o.state}</td>
        <td class="r">${o.qty}</td>
        <td class="r">${o.filled_qty}</td>
        <td>${o.osi}</td>
      </tr>`).join("");

  // Models
  const m1 = d.model001 || {};
  $("s-m1-session").textContent = m1.session_started ? "yes" : "no";
  $("s-m1-fired").textContent = m1.entry_fired ? "yes" : "no";
  $("s-m1-pos").textContent = m1.position_active ? "ACTIVE" : "flat";
  $("s-m1-pos").className = "mono " + (m1.position_active ? "pnl-pos" : "");
  $("s-m1-osi").textContent = m1.active_osi || "—";
  $("s-m1-paper").textContent = m1.paper_mode ? "paper" : "live";

  const m2 = d.model002 || {};
  $("s-m2-session").textContent = m2.session_started ? "yes" : "no";
  $("s-m2-enabled").textContent = m2.enabled ? "yes" : "no";
  $("s-m2-pos").textContent = m2.position_active ? "ACTIVE" : "flat";
  $("s-m2-pos").className = "mono " + (m2.position_active ? "pnl-pos" : "");
  $("s-m2-osi").textContent = m2.active_osi || "—";
  $("s-m2-paper").textContent = m2.paper_mode ? "paper" : "live";

  // Positions
  const pos = d.positions || {};
  $("s-pos-count").textContent = pos.open_count ?? "—";
  $("s-pos-owners").textContent = Object.entries(pos.by_owner || {})
    .map(([o, n]) => `${o}:${n}`).join(" · ") || "—";
  $("s-pos-sub").textContent = pos.open_count === 0
    ? "flat" : `${pos.open_count} open`;

  // Streams detail
  $("s-streams").innerHTML = `
    <div class="sys-row"><span>stock stream</span><span class="mono">${streams.stock_stream_status || "—"}</span></div>
    <div class="sys-row"><span>option stream</span><span class="mono">${streams.option_stream_status || "—"}</span></div>
    <div class="sys-row"><span>trading stream</span><span class="mono">${streams.trading_stream_status || "—"}</span></div>
    <div class="sys-row"><span>L2 health</span><span class="mono">${streams.l2_healthy ? "healthy" : "stale/missing"}</span></div>
  `;

  // TSLA
  const tsla_mid = streams.tsla_mid;
  const gap = streams.gap_pct;
  $("s-tsla-mid").textContent = tsla_mid != null ? "$" + tsla_mid.toFixed(2) : "—";
  $("s-tsla-bid").textContent = streams.tsla_bid != null ? "$" + streams.tsla_bid.toFixed(2) : "—";
  $("s-tsla-ask").textContent = streams.tsla_ask != null ? "$" + streams.tsla_ask.toFixed(2) : "—";
  $("s-tsla-prev").textContent = streams.prev_close != null ? "$" + streams.prev_close.toFixed(2) : "—";
  $("s-tsla-gap").textContent = fmtPct(gap, true);
  $("s-tsla-gap").className = "dash-metric-val mono " + pnlClass(gap);
  $("s-tsla-halt").textContent = streams.tsla_halted ? "HALTED" : "open";
  $("s-tsla-halt").className = "dash-metric-val mono " + (streams.tsla_halted ? "pnl-neg" : "pnl-pos");
  $("s-tsla-sub").textContent = streams.live_data_ready ? "live feed ready" : "warming up";
}

document.addEventListener("DOMContentLoaded", () => {
  refresh();
  setInterval(refresh, POLL_MS);
});
