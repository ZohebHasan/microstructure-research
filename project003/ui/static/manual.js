// Manual desk client. Replaces the old app.js manual-desk wiring.
// Talks only to /api/manual/* endpoints. Updates basic position UI.
// Elaborate UI elements (cascade chart, peak markers) are inert.

(function () {
  "use strict";

  let direction = "long";
  let pollTimer = null;

  function $(id) { return document.getElementById(id); }

  function setText(id, v) {
    const el = $(id);
    if (el !== null) el.textContent = v;
  }

  // ── Direction toggle ─────────────────────────────────────────────
  window.setDirection = function (d) {
    direction = d === "short" ? "short" : "long";
    const lBtn = $("btn-long");
    const sBtn = $("btn-short");
    if (lBtn) lBtn.classList.toggle("active", direction === "long");
    if (sBtn) sBtn.classList.toggle("active", direction === "short");
    enableExecute();
  };

  function enableExecute() {
    const btn = $("btn-execute");
    if (!btn) return;
    btn.disabled = false;
    btn.classList.remove("locked");
  }

  // ── Entry ────────────────────────────────────────────────────────
  window.submitEntry = async function () {
    const btn = $("btn-execute");
    if (btn) { btn.disabled = true; btn.textContent = "WORKING…"; }
    try {
      const res = await fetch("/api/manual/force-entry", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ direction: direction }),
      });
      const data = await res.json();
      if (data.status !== "ok") {
        toast(`Entry blocked: ${data.reason || data.message || "unknown"}`,
              "err");
      } else {
        toast(`Entry placed (${direction})`, "ok");
      }
    } catch (e) {
      toast(`Entry failed: ${e}`, "err");
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "EXECUTE"; }
      refreshState();
    }
  };

  // ── Exit ─────────────────────────────────────────────────────────
  window.submitExit = async function () {
    const btn = $("btn-exit-execute");
    if (btn) { btn.disabled = true; btn.textContent = "EXITING…"; }
    try {
      const res = await fetch("/api/manual/force-exit", { method: "POST" });
      const data = await res.json();
      if (data.status === "started") {
        toast("Exit submitted — closing…", "ok");
        pollExitJob(data.job_id);
      } else {
        toast(`Exit blocked: ${data.reason || data.message || "unknown"}`,
              "err");
      }
    } catch (e) {
      toast(`Exit failed: ${e}`, "err");
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "EXIT"; }
    }
  };

  async function pollExitJob(jobId) {
    for (let i = 0; i < 30; i++) {
      await new Promise(r => setTimeout(r, 1000));
      try {
        const r = await fetch("/api/manual/force-exit/status");
        const d = await r.json();
        if (d.status === "done") {
          const ok = d.result && d.result.status === "ok";
          toast(ok ? "Exit confirmed" : `Exit error: ${d.result && d.result.message}`,
                ok ? "ok" : "err");
          refreshState();
          return;
        }
      } catch (e) { /* keep polling */ }
    }
    toast("Exit poll timed out (60s) — check status manually", "warn");
  }

  // ── Status poller ────────────────────────────────────────────────
  async function refreshState() {
    try {
      const r = await fetch("/api/manual/status");
      const s = await r.json();
      renderState(s);
    } catch (e) {
      // network blip — keep polling
    }
  }

  function renderState(s) {
    const active = !!(s && (s.position_active || s.state === "open"));
    const activeBox = $("manual-active");
    const noBox = $("manual-no-position");
    if (activeBox) activeBox.style.display = active ? "" : "none";
    if (noBox) noBox.style.display = active ? "none" : "";
    const chip = $("manual-trade-chip");
    if (chip) {
      chip.textContent = active
        ? (s.active_direction || "—").toUpperCase()
        : "None";
    }
    if (active) {
      const osi = s.active_osi || "—";
      const dir = (s.active_direction || "long").toUpperCase();
      const px = s.current_price || s.current_mid || 0;
      const avg = s.entry_price || 0;
      const cts = s.contracts || 0;
      const pnlPct = s.pnl_pct || 0;
      const pnl$ = (px - avg) * cts * 100;
      setText("st-option", osi);
      setText("st-direction", dir);
      setText("st-pnl", `$${pnl$.toFixed(2)}`);
      setText("st-pnl-pct", `${pnlPct.toFixed(2)}%`);
      setText("st-current", `$${px.toFixed(2)}`);
      setText("st-avg", `avg $${avg.toFixed(2)}`);
      setText("st-contracts", String(cts));
      setText("st-be", `$${avg.toFixed(2)}`);
      const exitBtn = $("btn-exit-execute");
      if (exitBtn) { exitBtn.disabled = false; exitBtn.classList.remove("locked"); }
    }
  }

  // ── Toast ────────────────────────────────────────────────────────
  function toast(msg, kind) {
    const c = $("toast-container");
    if (!c) { console.log(`[TOAST/${kind}]`, msg); return; }
    const t = document.createElement("div");
    t.className = `toast toast-${kind || "info"}`;
    t.textContent = msg;
    c.appendChild(t);
    setTimeout(() => t.remove(), 4000);
  }

  // ── Boot ─────────────────────────────────────────────────────────
  document.addEventListener("DOMContentLoaded", function () {
    refreshState();
    pollTimer = setInterval(refreshState, 2500);
    // Allow execute button without selecting a size — minimal flow.
    enableExecute();
  });
})();
