// ============================================================
// CASCADE LADDER + LIVE PNL CHART
// Pure DOM/canvas, no external deps. Feeds from model001 status.
// ============================================================

(function () {
  'use strict';

  // Truly dynamic ladder. Window of ~7 visible levels that scales with the
  // current MFE/PnL position. As the trade moves up, the window shifts up.
  // No cap. Steps grow logarithmically beyond +200% so a +30,000% moonshot
  // is still readable.
  function levelStep(pct) {
    if (pct < 200) return 20;     // 30, 50, 70, 90, 110, 130, 150, 170, 190
    if (pct < 500) return 50;     // 200, 250, 300, 350, 400, 450
    if (pct < 1000) return 100;   // 500, 600, 700, 800, 900
    if (pct < 5000) return 500;   // 1000, 1500, 2000, ...
    return 1000;                  // 5000, 6000, 7000, ...
  }

  // Visual window: bottom = max(-60, mae - 10), top = max(120, mfe + step*2, nextLevel + step*2)
  let viewMin = -60, viewMax = 120;

  function pnlToBottom(pnlPct) {
    const clamped = Math.max(viewMin, Math.min(viewMax, pnlPct));
    return ((clamped - viewMin) / (viewMax - viewMin)) * 100;
  }

  function buildLevels(currentMfe, currentPnl, currentMae, nextLevel) {
    // Compute view window
    const mfe = Math.max(0, currentMfe || 0);
    const mae = Math.min(0, currentMae || 0);
    const upStep = levelStep(Math.max(mfe, nextLevel || 30));
    viewMax = Math.max(120, mfe + upStep * 2, (nextLevel || 30) + upStep * 2);
    viewMin = Math.min(-60, mae - 10);

    const levels = [];
    // Always include hard stop and entry as anchor points
    if (viewMin <= -50) {
      levels.push({ pct: -50, label: '−50%', tag: 'Hard stop', cls: 'q-down' });
    }
    levels.push({ pct: 0, label: '0%', tag: 'Entry', cls: '' });

    // Generate vote levels from 30 upwards using variable step
    let pct = 30;
    while (pct <= viewMax) {
      levels.push({ pct, label: '+' + pct + '%', tag: 'Vote', cls: '' });
      pct += levelStep(pct);
    }
    return levels;
  }

  function updateLadder(state) {
    // state: { active, pnl_pct, mfe_pct, cascade_state, next_level, votes, classifier_p, realized, remaining, runner_floor }
    const ladder = document.getElementById('m2-ladder');
    if (!ladder) return;

    // No active trade: reset all cascade panel fields so we don't render
    // stale state from the previous trade.
    if (!state || !state.active) {
      [...ladder.querySelectorAll('.q-ladder-marker')].forEach(n => n.remove());
      const cursorEl = document.getElementById('m2-ladder-cursor');
      if (cursorEl) {
        cursorEl.style.bottom = '50%';
        cursorEl.dataset.pnl = '0%';
        cursorEl.style.background = 'var(--q-fg-mute)';
        cursorEl.style.boxShadow = 'none';
      }
      const fillEl = document.getElementById('m2-ladder-fill');
      if (fillEl) { fillEl.style.bottom = '50%'; fillEl.style.top = '50%'; }
      // Reset right-column readouts
      for (let i = 0; i < 3; i++) {
        const slot = document.getElementById('m2-vote-' + i);
        if (slot) {
          slot.classList.remove('q-yes', 'q-no', 'q-pending');
          slot.textContent = '—';
        }
      }
      const setText = (id, txt, color) => {
        const el = document.getElementById(id);
        if (!el) return;
        el.textContent = txt;
        if (color) el.style.color = color;
      };
      setText('m2-vote-meta', 'awaiting trade');
      setText('m2-classifier-p', '—', 'var(--q-fg-mute)');
      setText('m2-cascade-split', '—');
      setText('m2-runner-floor', '—', 'var(--q-fg-mute)');
      setText('m2-ladder-state', 'Idle', 'var(--q-fg-mute)');
      setText('m2-ladder-pnl', '—', 'var(--q-fg-mute)');
      const stateChip = document.getElementById('m2-cascade-state-chip');
      if (stateChip) { stateChip.textContent = 'Idle'; stateChip.className = 'q-chip'; }
      return;
    }

    // Re-render markers
    const fill = document.getElementById('m2-ladder-fill');
    const cursor = document.getElementById('m2-ladder-cursor');

    // Clear existing markers (keep axis, fill, cursor)
    [...ladder.querySelectorAll('.q-ladder-marker')].forEach(n => n.remove());

    const mfe = (state && typeof state.mfe_pct === 'number') ? state.mfe_pct * 100 : 0;
    const pnl = (state && typeof state.pnl_pct === 'number') ? state.pnl_pct * 100 : 0;
    const nextLevel = (state && typeof state.next_level === 'number') ? state.next_level * 100 : 30;
    const cascadeState = (state && state.cascade_state) || 'idle';

    const mae = (state && typeof state.mae_pct === 'number') ? state.mae_pct * 100 : 0;
    const levels = buildLevels(mfe, pnl, mae, nextLevel);
    levels.forEach(lvl => {
      const m = document.createElement('div');
      m.className = 'q-ladder-marker';
      m.dataset.pct = lvl.pct;
      m.style.bottom = pnlToBottom(lvl.pct) + '%';

      const tickLbl = document.createElement('span');
      tickLbl.className = 'q-ladder-tick-label' + (lvl.pct < 0 ? ' q-down' : '');
      tickLbl.textContent = lvl.label;

      const tick = document.createElement('span');
      tick.className = 'q-ladder-tick';

      const tag = document.createElement('span');
      tag.className = 'q-ladder-tag ' + lvl.cls;
      tag.textContent = lvl.tag;

      // Status: passed / active / pending
      if (lvl.pct > 0 && lvl.pct < nextLevel - 0.001) {
        tag.classList.add('q-passed');
      }
      if (Math.abs(lvl.pct - nextLevel) < 0.001 && state && state.active) {
        tag.classList.add('q-active');
      }
      if (lvl.pct < 0) {
        tag.style.color = 'var(--q-down)';
        tag.style.borderColor = 'rgba(255,58,92,0.4)';
        tag.style.background = 'rgba(255,58,92,0.06)';
      }

      m.appendChild(tickLbl);
      m.appendChild(tick);
      m.appendChild(tag);
      ladder.insertBefore(m, fill);
    });

    if (cursor) {
      cursor.style.bottom = pnlToBottom(pnl) + '%';
      cursor.dataset.pnl = (pnl >= 0 ? '+' : '') + pnl.toFixed(1) + '%';
      cursor.style.background = pnl >= 0 ? 'var(--q-up)' : 'var(--q-down)';
      cursor.style.boxShadow = pnl >= 0
        ? '0 0 8px rgba(0,214,143,0.6)'
        : '0 0 8px rgba(255,58,92,0.6)';
    }
    if (fill) {
      const fromB = pnlToBottom(0);
      const toB = pnlToBottom(pnl);
      const lo = Math.min(fromB, toB);
      const hi = Math.max(fromB, toB);
      fill.style.bottom = lo + '%';
      fill.style.top = (100 - hi) + '%';
      fill.style.background = pnl >= 0
        ? 'linear-gradient(180deg, rgba(0,214,143,0.18) 0%, rgba(0,214,143,0.02) 100%)'
        : 'linear-gradient(180deg, rgba(255,58,92,0.02) 0%, rgba(255,58,92,0.18) 100%)';
    }

    // Voting indicator
    const votes = (state && state.votes) || [];
    for (let i = 0; i < 3; i++) {
      const slot = document.getElementById('m2-vote-' + i);
      if (!slot) continue;
      slot.classList.remove('q-yes', 'q-no', 'q-pending');
      if (i < votes.length) {
        const v = votes[i];
        slot.textContent = v.p.toFixed(2);
        slot.classList.add(v.is_yes ? 'q-yes' : 'q-no');
      } else if (state && state.active && state.voting_active && i === votes.length) {
        slot.textContent = '...';
        slot.classList.add('q-pending');
      } else {
        slot.textContent = '—';
      }
    }

    // Vote meta + classifier P
    const voteMeta = document.getElementById('m2-vote-meta');
    if (voteMeta) {
      if (!state || !state.active) {
        voteMeta.textContent = 'awaiting trade';
      } else if (state.voting_active) {
        const yes = votes.filter(v => v.is_yes).length;
        const no = votes.filter(v => !v.is_yes).length;
        voteMeta.textContent = `${yes} YES · ${no} NO · majority on lock`;
      } else if (cascadeState === 'protect') {
        voteMeta.textContent = 'cut taken — runner trailing';
      } else if (cascadeState === 'moonshot') {
        voteMeta.textContent = `next vote @ +${nextLevel.toFixed(0)}% MFE`;
      } else {
        voteMeta.textContent = `awaiting +${nextLevel.toFixed(0)}% trigger`;
      }
    }

    const cP = document.getElementById('m2-classifier-p');
    if (cP) {
      const p = (state && typeof state.classifier_p === 'number') ? state.classifier_p : null;
      if (p === null) {
        cP.textContent = '--';
        cP.style.color = 'var(--q-fg-mute)';
      } else {
        cP.textContent = p.toFixed(3);
        cP.style.color = p >= 0.40 ? 'var(--q-up)' : 'var(--q-down)';
      }
    }

    // State chip + label (title case)
    const stateChip = document.getElementById('m2-cascade-state-chip');
    const ladderState = document.getElementById('m2-ladder-state');
    if (stateChip || ladderState) {
      const raw = cascadeState || 'idle';
      const text = raw.charAt(0).toUpperCase() + raw.slice(1);
      if (stateChip) {
        stateChip.textContent = text;
        stateChip.className = 'q-chip';
        if (cascadeState === 'moonshot') stateChip.classList.add('q-on');
        else if (cascadeState === 'protect') stateChip.classList.add('q-warn');
        else if (cascadeState === 'running' && state && state.active) stateChip.classList.add('q-on');
      }
      if (ladderState) {
        ladderState.textContent = text;
        ladderState.style.color = cascadeState === 'protect' ? 'var(--q-warn)'
          : cascadeState === 'moonshot' ? 'var(--q-up)'
          : 'var(--q-accent)';
      }
    }

    const ladderPnl = document.getElementById('m2-ladder-pnl');
    if (ladderPnl) {
      ladderPnl.textContent = (pnl >= 0 ? '+' : '') + pnl.toFixed(1) + '%';
      ladderPnl.style.color = pnl >= 0 ? 'var(--q-up)' : 'var(--q-down)';
    }

    // Position split
    const split = document.getElementById('m2-cascade-split');
    if (split) {
      const realizedPct = (state && typeof state.realized === 'number') ? state.realized * 100 : 0;
      const remPct = (state && typeof state.remaining === 'number') ? state.remaining * 100 : 100;
      if (realizedPct > 0) {
        split.textContent = `${remPct.toFixed(0)}% open · ${realizedPct.toFixed(0)}% locked in`;
      } else {
        split.textContent = `${remPct.toFixed(0)}% open`;
      }
    }

    const runnerFloor = document.getElementById('m2-runner-floor');
    if (runnerFloor) {
      if (state && cascadeState === 'protect' && typeof state.runner_floor === 'number') {
        runnerFloor.textContent = (state.runner_floor * 100).toFixed(1) + '%';
        runnerFloor.style.color = 'var(--q-warn)';
      } else {
        runnerFloor.textContent = '--';
        runnerFloor.style.color = 'var(--q-fg-mute)';
      }
    }
  }

  // ============================================================
  // LIVE PNL CHART (canvas)
  // ============================================================
  const chartState = {
    points: [],          // [{t_min, pnl_pct}, ...]
    maxMin: 210,
    minPnl: -50,
    maxPnl: 110,
  };

  function pushChartPoint(tMin, pnlPct) {
    if (!chartState.points.length || chartState.points[chartState.points.length - 1].t_min !== tMin) {
      chartState.points.push({ t_min: tMin, pnl_pct: pnlPct });
    } else {
      chartState.points[chartState.points.length - 1].pnl_pct = pnlPct;
    }
    drawChart();
  }

  function clearChart() {
    chartState.points = [];
    drawChart();
  }

  function drawChart() {
    const canvas = document.getElementById('m2-pnl-chart');
    if (!canvas) return;
    const ctx = canvas.getContext('2d');
    const W = canvas.width;
    const H = canvas.height;
    ctx.clearRect(0, 0, W, H);

    const padL = 50, padR = 20, padT = 10, padB = 24;
    const w = W - padL - padR;
    const h = H - padT - padB;

    const xMin = 0;
    const xMax = chartState.maxMin;
    const yMin = chartState.minPnl;
    const yMax = chartState.maxPnl;

    function xToPx(t) { return padL + (t - xMin) / (xMax - xMin) * w; }
    function yToPx(p) { return padT + (1 - (p - yMin) / (yMax - yMin)) * h; }

    // Grid horizontal lines
    ctx.font = '11px -apple-system, "SF Pro Display", system-ui, sans-serif';
    ctx.textBaseline = 'middle';
    ctx.textAlign = 'right';
    ctx.lineWidth = 1;

    const gridLevels = [-50, -25, 0, 30, 50, 70, 90];
    gridLevels.forEach(p => {
      const y = yToPx(p);
      ctx.strokeStyle = 'rgba(255,255,255,0.06)';
      if (p === 0) ctx.strokeStyle = 'rgba(255,255,255,0.18)';
      if (p === -50) ctx.strokeStyle = 'rgba(255,69,58,0.25)';
      if (p === 30) ctx.strokeStyle = 'rgba(191,90,242,0.35)';
      if (p === 50 || p === 70 || p === 90) ctx.strokeStyle = 'rgba(48,209,88,0.18)';
      ctx.setLineDash(p === 0 ? [] : [2, 4]);
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(W - padR, y);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = p === 0 ? 'rgba(245,245,247,0.55)' : p < 0 ? '#ff453a' : p === 30 ? '#bf5af2' : 'rgba(245,245,247,0.35)';
      ctx.fillText((p > 0 ? '+' : '') + p + '%', padL - 8, y);
    });

    // Vertical time grid (every 30 min)
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    for (let t = 0; t <= xMax; t += 30) {
      const x = xToPx(t);
      ctx.strokeStyle = 'rgba(255,255,255,0.04)';
      ctx.setLineDash([2, 4]);
      ctx.beginPath();
      ctx.moveTo(x, padT);
      ctx.lineTo(x, H - padB);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = 'rgba(245,245,247,0.35)';
      ctx.fillText(t + 'm', x, H - padB + 6);
    }

    // Force-exit marker @ 210
    const xForce = xToPx(210);
    ctx.strokeStyle = 'rgba(255,159,10,0.5)';
    ctx.setLineDash([5, 3]);
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(xForce, padT);
    ctx.lineTo(xForce, H - padB);
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = '#ff9f0a';
    ctx.textAlign = 'right';
    ctx.textBaseline = 'top';
    ctx.fillText('Force 13:00', xForce - 6, padT + 4);

    // PnL trajectory line
    if (chartState.points.length > 1) {
      ctx.lineWidth = 2.5;
      ctx.strokeStyle = '#bf5af2';
      ctx.shadowColor = 'rgba(191,90,242,0.4)';
      ctx.shadowBlur = 10;
      ctx.beginPath();
      chartState.points.forEach((pt, i) => {
        const x = xToPx(pt.t_min);
        const y = yToPx(pt.pnl_pct * 100);
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.stroke();
      ctx.shadowBlur = 0;

      // Fill under
      const lastPt = chartState.points[chartState.points.length - 1];
      const lastPnl = lastPt.pnl_pct * 100;
      ctx.fillStyle = lastPnl >= 0 ? 'rgba(48,209,88,0.10)' : 'rgba(255,69,58,0.10)';
      ctx.beginPath();
      const firstX = xToPx(chartState.points[0].t_min);
      const yZero = yToPx(0);
      ctx.moveTo(firstX, yZero);
      chartState.points.forEach(pt => {
        ctx.lineTo(xToPx(pt.t_min), yToPx(pt.pnl_pct * 100));
      });
      ctx.lineTo(xToPx(lastPt.t_min), yZero);
      ctx.closePath();
      ctx.fill();

      // End-point dot
      const last = chartState.points[chartState.points.length - 1];
      const lx = xToPx(last.t_min);
      const ly = yToPx(last.pnl_pct * 100);
      ctx.fillStyle = lastPnl >= 0 ? '#30d158' : '#ff453a';
      ctx.beginPath();
      ctx.arc(lx, ly, 4, 0, Math.PI * 2);
      ctx.fill();
    }
  }

  // Responsive resize
  function resizeChart() {
    const canvas = document.getElementById('m2-pnl-chart');
    if (!canvas) return;
    const dpr = window.devicePixelRatio || 1;
    const rect = canvas.parentElement.getBoundingClientRect();
    canvas.width  = Math.floor(rect.width * dpr);
    canvas.height = 240 * dpr;
    canvas.style.height = '240px';
    const ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    canvas.width = Math.floor(rect.width);
    canvas.height = 240;
    drawChart();
  }
  window.addEventListener('resize', resizeChart);
  document.addEventListener('DOMContentLoaded', () => {
    setTimeout(resizeChart, 100);
    // Render initial empty ladder
    updateLadder(null);
  });

  // Public API
  window.CascadeUI = {
    updateLadder,
    pushChartPoint,
    clearChart,
    drawChart,
    resizeChart,
  };
})();
