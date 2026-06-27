/* ── model001.js — Compound Acceleration Engine dashboard (v3) ── */

(function() {
  'use strict';

  var POLL_INTERVAL = 2000;
  var CASCADE_POLL_INTERVAL = 1500;
  var FORCE_EXIT_HOUR = 13;
  var pollTimer = null;
  var cascadeTimer = null;
  var countdownTimer = null;
  var sessionClockTimer = null;
  var currentTradeId = null;

  // ── Force exit (Issue 024 + immediate UI refresh) ──
  window.m2ForceExit = function(pct) {
    if (!confirm('Force exit ' + pct + '% of Model 001 position?')) return;
    fetch('/api/model001/force-exit', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({pct: pct}),
    }).then(function(r) { return r.json(); })
      .then(function(d) {
        if (d && d.status === 'ok') {
          if (d.result && d.result.pnl_pct !== undefined) {
            // Full close (or partial that consumed the last contracts)
            _toast('Closed — pnl ' + d.result.pnl_pct.toFixed(1) + '%', 'info');
          } else if (d.cut_qty !== undefined) {
            // True partial — contracts actually decremented
            _toast('Partial: sold ' + d.cut_qty + ', ' + d.contracts_remaining + ' remaining', 'info');
          } else {
            _toast('Exit ' + pct + '% acknowledged', 'info');
          }
          // Immediate UI refresh — don't wait 2s for the next poll cycle.
          // The backend has already updated; pull fresh state now.
          pollStatus(); pollCascade();
          // And again ~250ms later in case of read-after-write lag.
          setTimeout(function(){ pollStatus(); pollCascade(); }, 250);
          setTimeout(function(){ pollStatus(); pollCascade(); }, 800);
        } else {
          _toast('Exit failed: ' + (d && d.message ? d.message : 'unknown'), 'error');
        }
      })
      .catch(function(e) { _toast('Exit request error', 'error'); });
  };

  // ── Kill switch (Phase 5) ──
  // F39 fix (2026-05-14 audit): disable the button while the POST is
  // in flight so a rapid double-click can't fire two halt toggles
  // (halt → unhalt → halt in worst case).
  var _haltInFlight = false;
  window.setHalt = function(halt) {
    if (_haltInFlight) return;
    var msg = halt
      ? 'HALT MODEL 001?\n\nRejects all new entries until manually resumed.\nExisting positions are NOT closed.\n\nProceed?'
      : 'Resume model001 trading?';
    if (!confirm(msg)) return;
    _haltInFlight = true;
    var btnIds = ['btn-halt', 'btn-resume', 'btn-halt-toggle'];
    btnIds.forEach(function(id) {
      var el = document.getElementById(id);
      if (el) el.disabled = true;
    });
    fetch('/api/model001/halt', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({halt: !!halt}),
    }).then(function(r){ return r.json(); })
      .then(function(d) {
        _toast(halt ? 'Trading halted' : 'Trading resumed', 'info');
        refreshHaltUI();
        pollStatus();
      })
      .catch(function() { _toast('Halt toggle failed', 'error'); })
      .finally(function() {
        _haltInFlight = false;
        btnIds.forEach(function(id) {
          var el = document.getElementById(id);
          if (el) el.disabled = false;
        });
      });
  };
  // Halt state is fed by the WS `model001_halt` event (see subscriber at
  // bottom of file). Polling was removed — server pushes the bool on
  // change, diff filter drops dups.
  function refreshHaltUI(d) {
    if (!d) return;
    var bnr = document.getElementById('m2-halt-banner');
    var btn = document.getElementById('m2-kill-switch-btn');
    if (bnr) bnr.style.display = d.halted ? 'flex' : 'none';
    if (btn) btn.style.display = d.halted ? 'none' : 'inline-flex';
  }

  // ── Manual switch: cascade → baseline (only above BP limit) ──
  window.switchToBaseline = function() {
    if (!confirm(
      'SWITCH TO BASELINE EXIT?\n\n' +
      'Buying power has crossed the $7.5M reminder threshold.\n' +
      'Switching to baseline disables cascade voting:\n' +
      '  • Force exit at 13:00 ET\n' +
      '  • Hard stop at −50%\n' +
      '  • No moonshot voting / runner trail\n\n' +
      'You can re-enable cascade at any time.\n\nProceed?'
    )) return;
    fetch('/api/model001/cascade', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({enabled: false}),
    }).then(function(r){ return r.json(); })
      .then(function(d){ _toast(d.message || 'Switched to baseline', 'info'); updateCascadeUI(); })
      .catch(function(){ _toast('Switch failed', 'error'); });
  };

  window.reenableCascade = function() {
    if (!confirm('Re-enable CASCADE exit (graduated risk + voting)?')) return;
    fetch('/api/model001/cascade', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({enabled: true}),
    }).then(function(r){ return r.json(); })
      .then(function(d){ _toast(d.message || 'Cascade re-enabled', 'info'); updateCascadeUI(); })
      .catch(function(){ _toast('Re-enable failed', 'error'); });
  };

  // ── Cascade status: always-on by default, BP threshold = reminder only ──
  function updateCascadeUI() {
    fetch('/api/model001/cascade').then(function(r){ return r.json(); }).then(function(d) {
      if (d.status === 'error') return;
      var pill = document.getElementById('m2-cascade-pill');
      var statusLine = document.getElementById('m2-cascade-status-line');
      var reminder = document.getElementById('m2-cascade-reminder');
      var reenable = document.getElementById('m2-reenable-btn');
      var kpi = document.getElementById('m2-cascade-kpi');
      var mode = document.getElementById('m2-cascade-mode');
      var tag = document.getElementById('m2-cascade-tag');

      var enabled = !!d.enabled;        // user's exit-mode preference
      var below = d.below_threshold !== false;
      var using = !!d.currently_using;  // true only during an active cascade trade

      // BP-crossed-limit reminder + switch button (only when user still has cascade on)
      var switchBtn = document.getElementById('m2-switch-baseline-btn');
      if (reminder) reminder.style.display = (enabled && !below) ? 'inline-flex' : 'none';
      if (switchBtn) switchBtn.style.display = (enabled && !below) ? 'inline-flex' : 'none';
      // Re-enable button only when user has switched to baseline
      if (reenable) reenable.style.display = enabled ? 'none' : 'inline-flex';

      if (pill) {
        if (enabled) {
          pill.textContent = using ? 'CASCADE ACTIVE' : (below ? 'CASCADE ARMED' : 'CASCADE · OVER LIMIT');
          pill.className = 'pill on';
        } else {
          pill.textContent = 'BASELINE';
          pill.className = 'pill';
        }
      }
      if (statusLine) {
        statusLine.textContent = enabled
          ? (using ? 'cascade active · graduated risk · cut 70% @ +30% MFE'
                   : (below ? 'cascade armed · awaiting trade'
                            : 'cascade still ON · BP over $7.5M reminder'))
          : 'baseline (force 13:00 + −50% stop)';
      }
      if (kpi) {
        kpi.textContent = enabled ? (using ? 'ACTIVE' : 'ARMED') : 'BASELINE';
        kpi.className = 'q-kpi-value ' + (enabled ? (below ? 'q-up' : 'q-warn') : 'q-mute');
      }
      if (mode) mode.textContent = enabled ? (using ? 'cascade active' : 'cascade armed') : 'baseline';
      if (tag) {
        tag.textContent = enabled ? (using ? 'CASCADE ACTIVE' : (below ? 'CASCADE ARMED' : 'CASCADE OVER LIMIT'))
                                  : 'BASELINE EXIT';
        tag.className = 'q-tag ' + (enabled ? (below ? 'q-accent' : 'q-warn') : '');
      }
    });
  }

  // ── Toast helper ──
  function _toast(msg, type) {
    var c = document.getElementById('toast-container');
    if (!c) return;
    var t = document.createElement('div');
    t.className = 'toast toast-' + (type || 'info');
    t.textContent = msg;
    c.appendChild(t);
    setTimeout(function() { t.style.opacity = '0'; setTimeout(function() { t.remove(); }, 300); }, 3000);
  }

  // ── Format helpers ──
  function fmtMoney(v) {
    var n = Number(v || 0);
    return (n < 0 ? '-' : '') + '$' + Math.abs(n).toFixed(2);
  }
  function fmtMoneyBig(v) {
    var n = Number(v || 0);
    var sign = n < 0 ? '-' : '';
    var abs = Math.abs(n);
    if (abs >= 1e6) return sign + '$' + (abs / 1e6).toFixed(2) + 'M';
    if (abs >= 1e3) return sign + '$' + (abs / 1e3).toFixed(1) + 'K';
    return sign + '$' + abs.toFixed(0);
  }
  function fmtPct(v) {
    var n = Number(v || 0);
    return (n >= 0 ? '+' : '') + n.toFixed(1) + '%';
  }
  function fmtElapsed(seconds) {
    if (!seconds && seconds !== 0) return '--';
    var m = Math.floor(seconds / 60);
    var s = Math.floor(seconds % 60);
    return m + 'm ' + (s < 10 ? '0' : '') + s + 's';
  }
  // OSI fixed-width: ROOT(6, padded) + YYMMDD + C/P + STRIKE*1000(8 digits)
  // → "TSLA 5/7 $310 C". Returns the input unchanged on parse failure.
  function prettyOsi(osi) {
    if (!osi || typeof osi !== 'string' || osi.length < 15) return osi || '--';
    try {
      var root = osi.slice(0, 6).trim();
      var d = osi.slice(6, 12);
      var mm = parseInt(d.slice(2, 4), 10);
      var dd = parseInt(d.slice(4, 6), 10);
      var kind = osi.charAt(12);
      var strike = parseInt(osi.slice(-8), 10) / 1000;
      var strikeStr = strike % 1 === 0 ? String(strike) : strike.toFixed(2);
      return root + ' ' + mm + '/' + dd + ' $' + strikeStr + ' ' + kind;
    } catch (e) { return osi; }
  }
  function setVal(id, text, color) {
    var el = document.getElementById(id);
    if (!el) return;
    el.textContent = text;
    if (color) {
      el.classList.remove('q-up', 'q-down', 'q-warn', 'q-mute');
      // also strip legacy classes
      el.className = el.className.replace(/ (green|red|amber)/g, '');
      var map = { green: 'q-up', red: 'q-down', amber: 'q-warn' };
      el.classList.add(map[color] || color);
    }
  }

  // ── Force exit countdown (uses ET clock from server) ──
  var serverEtOffset = -4; // EDT default; refreshed from /api/system/status
  function updateCountdown() {
    var el = document.getElementById('m2-force-countdown');
    if (!el) return;
    // Countdown is meaningful only during an active trade. Otherwise show static label.
    if (!currentTradeId) {
      el.textContent = '13:00 ET';
      el.classList.remove('q-up', 'q-warn', 'q-down');
      el.classList.add('q-mute');
      return;
    }
    var now = new Date();
    var utcH = now.getUTCHours(), utcM = now.getUTCMinutes(), utcS = now.getUTCSeconds();
    var etH = utcH + serverEtOffset;
    if (etH < 0) etH += 24;
    var cur = etH * 3600 + utcM * 60 + utcS;
    var tgt = FORCE_EXIT_HOUR * 3600;
    var rem = tgt - cur;
    if (rem <= 0) { el.textContent = 'Expired'; el.classList.remove('q-up', 'q-warn', 'q-mute'); el.classList.add('q-down'); return; }
    var h = Math.floor(rem / 3600), m = Math.floor((rem % 3600) / 60), s = rem % 60;
    el.textContent = (h < 10 ? '0' : '') + h + ':' + (m < 10 ? '0' : '') + m + ':' + (s < 10 ? '0' : '') + s;
    el.classList.remove('q-up', 'q-warn', 'q-down', 'q-mute');
    el.classList.add(rem < 300 ? 'q-down' : rem < 1800 ? 'q-warn' : 'q-up');
  }

  function updateSessionClock() {
    var el = document.getElementById('m2-session-clock');
    if (!el) return;
    var now = new Date();
    var utcH = now.getUTCHours(), utcM = now.getUTCMinutes(), utcS = now.getUTCSeconds();
    var etH = utcH + serverEtOffset;
    if (etH < 0) etH += 24;
    var hh = (etH < 10 ? '0' : '') + etH;
    var mm = (utcM < 10 ? '0' : '') + utcM;
    var ss = (utcS < 10 ? '0' : '') + utcS;
    el.textContent = hh + ':' + mm + ':' + ss + ' ET';
  }

  // ── Flex ring rendering — handles both buffer formats ──
  function renderFlexRing(buffer) {
    if (!buffer || !Array.isArray(buffer)) return;
    for (var i = 0; i < 7; i++) {
      var slot = document.getElementById('m2-flex-' + i);
      if (!slot) continue;
      slot.className = 'model-flex-slot';
      if (i >= buffer.length) continue;
      var v = buffer[i];
      if (typeof v === 'string') {
        if (v === 'long' || v === 'L') slot.classList.add('long');
        else if (v === 'short' || v === 'S') slot.classList.add('short');
        else slot.classList.add('miss');
      } else if (v === 1 || v === true) {
        slot.classList.add('long');
      } else if (v === -1) {
        slot.classList.add('short');
      } else if (v === 0 || v === false) {
        slot.classList.add('miss');
      }
    }
  }

  // ── Status apply (fed by WS `model001_full` event) ──
  // Was a 1Hz GET poll; server now pushes the same payload through the
  // WS bus and we read it from window.wsStore on every WS event. To
  // preserve the inner-function body unchanged (1000+ lines deep), we
  // synthesize the promise chain it expects, resolving immediately with
  // the latest wsStore value.
  function pollStatus() {
    var d = window.wsStore && window.wsStore.model001_full;
    if (!d) {
      // Backward-compat: first call before WS connects.
      // Schedule a retry via the next WS event; do nothing now.
      return;
    }
    Promise.resolve(d)
      .then(function(r) { return r; })
      .then(function(d) {
        // ── Header: capital quota / traded toggle ──
        // Before the day's trade fires: label = "Available capital quota",
        // value = the BP that's allocated to this model.
        // After the day's trade fires: label = "Model 001 traded",
        // value blank (the BP isn't the relevant signal anymore).
        var bpLabel = document.getElementById('m2-bp-label');
        var bpVal = document.getElementById('m2-paper-bp');
        var traded = !!d.entry_fired;
        // effective_bp is mode-aware (paper compounding pool vs. live BP).
        // Computed once here because downstream P&L% also reads it.
        var effBp = (d.effective_bp !== undefined && d.effective_bp !== null)
          ? d.effective_bp : d.paper_bp;
        if (bpLabel) bpLabel.textContent = traded ? 'Model 001 traded' : 'Available capital quota';
        if (bpVal) {
          if (traded) {
            bpVal.textContent = '';
            bpVal.style.display = 'none';
          } else {
            bpVal.style.display = '';
            if (effBp !== undefined) {
              bpVal.textContent = '$' + Number(effBp || 0).toLocaleString(
                'en-US', {minimumFractionDigits: 0, maximumFractionDigits: 0});
            }
          }
        }

        var sumPnl = (d.summary && d.summary.total_pnl !== undefined) ? d.summary.total_pnl : null;
        if (sumPnl !== null) {
          var pnlEl = document.getElementById('m2-pnl-today');
          if (pnlEl) {
            pnlEl.textContent = fmtMoneyBig(sumPnl);
            pnlEl.classList.remove('q-up', 'q-down');
            pnlEl.classList.add(sumPnl >= 0 ? 'q-up' : 'q-down');
          }
          var pnlPctEl = document.getElementById('m2-pnl-pct-today');
          // Use effective BP for pnl% so cash mode is computed against
          // the live pool, not the paper compounding tracker.
          if (pnlPctEl && effBp) {
            var pctVal = (sumPnl / Number(effBp)) * 100;
            pnlPctEl.textContent = fmtPct(pctVal);
          }
        }

        // Session state
        var sessEl = document.getElementById('m2-session-state');
        if (sessEl) {
          var ss = d.entry_window_open ? 'Window open'
            : d.position_active ? 'In trade'
            : d.session_started ? 'Armed'
            : 'Idle';
          sessEl.textContent = ss;
          sessEl.classList.remove('q-up', 'q-down', 'q-warn', 'q-mute');
          sessEl.classList.add(ss === 'In trade' ? 'q-up' : ss === 'Window open' ? 'q-warn' : 'q-mute');
        }
        var sessWin = document.getElementById('m2-session-window');
        if (sessWin && d.entry_window_remaining) {
          sessWin.textContent = d.entry_window_remaining + ' remaining';
        } else if (sessWin) {
          sessWin.textContent = 'Entry 9:45–10:04 ET';
        }

        // Day prob KPI
        if (d.day_prob !== undefined && d.day_prob !== null) {
          var dpEl = document.getElementById('m2-day-prob-kpi');
          if (dpEl) {
            dpEl.textContent = (d.day_prob * 100).toFixed(0) + '%';
            dpEl.classList.remove('q-up', 'q-down', 'q-warn');
            dpEl.classList.add(d.day_prob >= 0.6 ? 'q-up' : d.day_prob >= 0.4 ? 'q-warn' : 'q-down');
          }
          setVal('m2-day-prob', (d.day_prob * 100).toFixed(1) + '%',
                 d.day_prob >= 0.6 ? 'green' : d.day_prob >= 0.4 ? 'amber' : 'red');
        } else {
          setVal('m2-day-prob', 'WAITING', 'amber');
        }

        // Regime KPI
        if (d.regime) {
          setVal('m2-regime-kpi', String(d.regime).toUpperCase(), null);
        }
        if (d.regime_score !== undefined) {
          var rs = document.getElementById('m2-regime-score-kpi');
          if (rs) rs.textContent = 'SCORE ' + Number(d.regime_score).toFixed(2);
        }

        // Entry window
        if (d.entry_window_open) {
          var rem = d.entry_window_remaining || '';
          setVal('m2-entry-window', 'OPEN' + (rem ? ' (' + rem + ')' : ''), 'green');
        } else {
          setVal('m2-entry-window', 'CLOSED', 'red');
        }

        // Flex
        if (d.flex_agree !== undefined) {
          setVal('m2-flex-state', d.flex_agree + ' / 7 agree',
                 d.flex_agree >= 3 ? 'green' : 'amber');
        }
        if (d.flex_buffer) renderFlexRing(d.flex_buffer);

        // Cutoff
        if (d.cutoff_score !== undefined) {
          setVal('m2-cutoff-score', d.cutoff_score, d.cutoff_score < 35 ? 'green' : 'red');
        }

        // Ensemble probs (V1, mega)
        if (d.ensemble) {
          var en = d.ensemble;
          if (en.v1_proba !== undefined) {
            setVal('m2-v1-probs', en.v1_proba.toFixed(3) + ' (long bias)');
          }
          var mL = (en.mega_long_proba !== undefined) ? en.mega_long_proba.toFixed(2) : '--';
          var mS = (en.mega_short_proba !== undefined) ? en.mega_short_proba.toFixed(2) : '--';
          setVal('m2-mega-probs', mL + ' / ' + mS);
        }

        // Last signal
        if (d.last_signal_direction) {
          setVal('m2-last-signal', d.last_signal_direction.toUpperCase(),
                 d.last_signal_direction === 'long' ? 'green' : 'red');
        }
        if (d.last_signal_time) setVal('m2-signal-time', d.last_signal_time);

        setVal('m2-engine-mode', d.paper_mode ? 'PAPER' : 'LIVE',
               d.paper_mode ? 'amber' : 'red');

        // Engine tick (last update)
        var et = document.getElementById('m2-engine-tick');
        if (et) {
          var nowt = new Date();
          var hh = String(nowt.getHours()).padStart(2, '0');
          var mm = String(nowt.getMinutes()).padStart(2, '0');
          var ss = String(nowt.getSeconds()).padStart(2, '0');
          et.textContent = hh + ':' + mm + ':' + ss;
        }

        // ── Active Position ──
        var tradeEl = document.getElementById('m2-active-trade');
        var noPos = document.getElementById('m2-no-position');
        var tradeChip = document.getElementById('m2-trade-chip');

        if (d.position_active && d.position) {
          if (tradeEl) tradeEl.style.display = '';
          if (noPos) noPos.style.display = 'none';
          if (tradeChip) { tradeChip.textContent = 'Open'; tradeChip.className = 'q-chip q-on'; }

          var p = d.position;
          // New trade detection — clear chart
          var tradeKey = (p.symbol || '') + '|' + (p.entry_time || p.entry_price);
          if (tradeKey !== currentTradeId) {
            currentTradeId = tradeKey;
            if (window.CascadeUI && window.CascadeUI.clearChart) window.CascadeUI.clearChart();
          }

          setVal('m2-trade-symbol', p.option_pretty || p.symbol || '--');
          setVal('m2-trade-direction', (p.direction || '--').toUpperCase());
          setVal('m2-trade-contracts', p.contracts || '--');
          setVal('m2-trade-entry', p.entry_price ? fmtMoney(p.entry_price) : '--');
          setVal('m2-trade-mid', p.current_mid ? fmtMoney(p.current_mid) : '--');
          if (p.pnl !== undefined) setVal('m2-trade-pnl', fmtMoney(p.pnl), p.pnl >= 0 ? 'green' : 'red');
          if (p.pnl_pct !== undefined) setVal('m2-trade-pnl-pct', fmtPct(p.pnl_pct), p.pnl_pct >= 0 ? 'green' : 'red');
          // Issue 021: position.mfe is the legacy scheduler field which
          // doesn't update reliably. The cascade tracker has the correct
          // MFE/MAE — pollCascade() updates them via window._lastCascadeState.
          var lcs = window._lastCascadeState || {};
          var mfeFromCascade = (typeof lcs.mfe_pct === 'number') ? lcs.mfe_pct * 100 : null;
          var maeFromCascade = (typeof lcs.mae_pct === 'number') ? lcs.mae_pct * 100 : null;
          if (mfeFromCascade !== null) setVal('m2-trade-mfe', fmtPct(mfeFromCascade), 'green');
          else if (p.mfe !== undefined) setVal('m2-trade-mfe', fmtMoney(p.mfe), 'green');
          if (maeFromCascade !== null) setVal('m2-trade-mae', fmtPct(maeFromCascade), 'red');
          else if (p.mae !== undefined) setVal('m2-trade-mae', fmtMoney(p.mae), 'red');
          if (p.elapsed_seconds !== undefined) setVal('m2-trade-elapsed', fmtElapsed(p.elapsed_seconds));
          if (p.stop_distance !== undefined) setVal('m2-stop-distance', fmtMoney(p.stop_distance));

          // Push chart point
          if (window.CascadeUI && p.elapsed_seconds !== undefined && p.pnl_pct !== undefined) {
            var tMin = p.elapsed_seconds / 60;
            window.CascadeUI.pushChartPoint(tMin, p.pnl_pct / 100);
          }
          var chartPnl = document.getElementById('m2-chart-pnl');
          if (chartPnl && p.pnl_pct !== undefined) {
            chartPnl.textContent = fmtPct(p.pnl_pct);
            chartPnl.classList.remove('q-up', 'q-down');
            chartPnl.classList.add(p.pnl_pct >= 0 ? 'q-up' : 'q-down');
          }
          var chartStatus = document.getElementById('m2-chart-status');
          if (chartStatus) chartStatus.textContent = 'live · ' + (p.elapsed_seconds ? fmtElapsed(p.elapsed_seconds) : '');

          if (!countdownTimer) {
            countdownTimer = setInterval(updateCountdown, 1000);
            updateCountdown();
          }
        } else {
          if (tradeEl) tradeEl.style.display = 'none';
          if (noPos) noPos.style.display = '';
          if (tradeChip) { tradeChip.textContent = 'None'; tradeChip.className = 'q-chip'; }
          if (countdownTimer) { clearInterval(countdownTimer); countdownTimer = null; }
          var chartStatus2 = document.getElementById('m2-chart-status');
          if (chartStatus2) chartStatus2.textContent = 'awaiting trade';
          var chartPnl2 = document.getElementById('m2-chart-pnl');
          if (chartPnl2) { chartPnl2.textContent = '--'; chartPnl2.classList.remove('q-up', 'q-down'); }
          currentTradeId = null;
          updateCountdown();   // revert force-exit KPI to "13:00 ET"
        }

        // ── Trade log + summary ──
        // The trade log table shows the last N closed trades (any date).
        // The "Trades today" KPI uses summary.trades (date-filtered server-side).
        if (d.recent_trades) {
          renderTradeLog(d.recent_trades || []);
        }
        if (d.summary) {
          var s = d.summary;
          var nToday = Number(s.trades || 0);
          setVal('m2-trade-count', nToday === 1 ? '1 trade' : nToday + ' trades');
          setVal('m2-trade-count-kpi', String(nToday));
          var rec = document.getElementById('m2-trade-record');
          if (rec) {
            if (nToday > 0) {
              rec.textContent = s.wins + 'W / ' + s.losses + 'L · ' + Number(s.win_rate || 0).toFixed(0) + '% WR';
            } else {
              rec.textContent = 'No trades yet';
            }
          }
        }
      })
      .catch(function() {
        var pill = document.getElementById('m2-status-pill');
        if (pill) { pill.textContent = 'Offline'; pill.className = 'algo-online-pill'; }
      });
  }

  // ── Cascade-debug apply (fed by WS `model001_cascade_debug` event) ──
  // Was a 2Hz GET poll; now read from wsStore on each WS dispatch.
  function pollCascade() {
    var d = window.wsStore && window.wsStore.model001_cascade_debug;
    if (!d) return;
    Promise.resolve(d)
      .then(function(r) { return r; })
      .then(function(d) {
        if (!window.CascadeUI) return;
        var state = {
          active: !!d.tracker_active,
          pnl_pct: (d.current_pnl_pct !== undefined) ? d.current_pnl_pct : 0,
          mfe_pct: (d.mfe_pct !== undefined) ? d.mfe_pct : 0,
          cascade_state: d.state || 'idle',
          next_level: (d.next_level !== undefined) ? d.next_level : 0.30,
          votes: d.votes || [],
          voting_active: !!d.voting_active,
          classifier_p: (d.last_classifier_p !== undefined) ? d.last_classifier_p : null,
          realized: (d.realized !== undefined) ? d.realized : 0,
          remaining: (d.remaining !== undefined) ? d.remaining : 1.0,
          runner_floor: d.runner_floor,
        };
        // Cache for the position panel to read MFE/MAE from (Issue 021)
        window._lastCascadeState = state;
        window.CascadeUI.updateLadder(state);
      })
      .catch(function() { /* endpoint optional */ });
  }

  function renderTradeLog(trades) {
    var tbody = document.getElementById('m2-trade-log');
    if (!tbody) return;
    if (!trades.length) {
      tbody.innerHTML = '<tr class="model-trade-empty"><td colspan="10" class="q-mute" style="text-align:center; padding:20px;">No trades yet</td></tr>';
      return;
    }
    var html = '';
    for (var i = 0; i < trades.length && i < 12; i++) {
      var t = trades[i];
      var pnl = Number(t.pnl || t.pnl_dollar || 0);
      var pnlPct = Number(t.pnl_pct || 0);
      var mfe = Number(t.mfe_pct || 0);
      var dir = (t.direction || '--').toUpperCase();
      var dirCls = dir === 'LONG' ? 'q-up' : dir === 'SHORT' ? 'q-down' : '';
      html += '<tr>'
        + '<td class="q-mute">' + (t.date || '--') + '</td>'
        + '<td class="' + dirCls + '">' + dir + '</td>'
        + '<td class="q-mono">' + prettyOsi(t.symbol || t.option_symbol) + '</td>'
        + '<td>' + (t.entry_price ? fmtMoney(t.entry_price) : '--') + '</td>'
        + '<td>' + (t.exit_price ? fmtMoney(t.exit_price) : '--') + '</td>'
        + '<td class="' + (pnl >= 0 ? 'q-up' : 'q-down') + '">' + fmtMoney(pnl) + '</td>'
        + '<td class="' + (pnlPct >= 0 ? 'q-up' : 'q-down') + '">' + fmtPct(pnlPct) + '</td>'
        + '<td class="q-mute">' + (mfe ? fmtPct(mfe) : '--') + '</td>'
        + '<td class="q-mute">' + (t.exit_reason || '--') + '</td>'
        + '<td class="q-mute">' + (t.latency_ms ? t.latency_ms + 'ms' : '--') + '</td>'
        + '</tr>';
    }
    tbody.innerHTML = html;
  }

  // ── WS subscriber: model001 state ──
  // Receives the `model001` event (and any other event the page wants to
  // react to). Connection + reconnect are owned by app.js's WSClient,
  // which both /dashboard and /model001 load. We just register a renderer.
  function connectStreamM1() {
    if (typeof window.WSClient === "undefined") {
      setTimeout(connectStreamM1, 50);
      return;
    }
    window.WSClient.addRenderer(function(d, t) {
      try {
        var m = d.model001;
        if (!m) return;
        if (m.position && m.position.current_mid !== undefined) {
          setVal('m2-trade-mid', fmtMoney(m.position.current_mid));
          if (m.position.pnl !== undefined) setVal('m2-trade-pnl', fmtMoney(m.position.pnl), m.position.pnl >= 0 ? 'green' : 'red');
          if (m.position.pnl_pct !== undefined) {
            setVal('m2-trade-pnl-pct', fmtPct(m.position.pnl_pct), m.position.pnl_pct >= 0 ? 'green' : 'red');
            if (window.CascadeUI && m.position.elapsed_seconds !== undefined) {
              window.CascadeUI.pushChartPoint(m.position.elapsed_seconds / 60, m.position.pnl_pct / 100);
            }
          }
        }
        if (m.flex_buffer) renderFlexRing(m.flex_buffer);
      } catch (err) {}
    });
    // WSClient.connect() is idempotent enough — app.js already calls it
    // from connectStream(). If model001.js is on a page where app.js
    // didn't run yet, call it ourselves.
    if (window.WSClient && !window.WSClient.metrics.connected
        && window.WSClient.metrics.connectAttempts === 0) {
      window.WSClient.connect();
    }
  }
  // Legacy entrypoint name still referenced elsewhere in this file.
  var connectSSE = connectStreamM1;

  // ── ET offset + read-only banner (fed by WS `system_status` event) ──
  function refreshEtOffset() {
    var d = window.wsStore && window.wsStore.system_status;
    if (!d) return;
    if (d.time_et) {
      var m = String(d.time_et).match(/(\d{2}):(\d{2}):(\d{2})/);
      if (m) {
        var serverEtH = parseInt(m[1], 10);
        var nowUtc = new Date().getUTCHours();
        var diff = serverEtH - nowUtc;
        if (diff > 12) diff -= 24;
        if (diff < -12) diff += 24;
        serverEtOffset = diff;
      }
    }
    var ro = !!d.ibkr_read_only;
    var bnr = document.getElementById('m2-readonly-banner');
    if (bnr) bnr.style.display = ro ? 'flex' : 'none';
  }

  // ── Init ──
  // All prior fetch polls are gone. Page state comes from WSClient events
  // pushed by the server's ws_producers loop. Per-event subscribers below
  // dispatch incoming WS frames to the right handler.
  updateCascadeUI();
  updateSessionClock();
  updateCountdown();   // initial render — shows "13:00 ET" while idle
  sessionClockTimer = setInterval(updateSessionClock, 1000);
  // updateCascadeUI is cheap and reads from window._lastCascadeState which
  // pollCascade populates; ticking it locally keeps the in-vote countdown
  // animation smooth even between server pushes.
  var cascadeUiTimer = setInterval(updateCascadeUI, 5000);
  // Countdown ticks only while a trade is active — the per-trade timer is
  // started/stopped by pollStatus when position_active flips.
  connectSSE();

  // ── WS event subscriber: route incoming events to handlers ──
  // Polling timers are dead; this subscriber is the only path from server
  // state to renderer functions.
  function _wireWsSubscribers() {
    if (typeof window.WSClient === "undefined") {
      setTimeout(_wireWsSubscribers, 50);
      return;
    }
    window.WSClient.addRenderer(function(store, t) {
      try {
        if (t === "model001_full" || t === "hello" || t === "sse_fallback") {
          pollStatus();
        }
        if (t === "model001_cascade_debug" || t === "hello" || t === "sse_fallback") {
          pollCascade();
        }
        if (t === "model001_halt" || t === "hello" || t === "sse_fallback") {
          refreshHaltUI(store.model001_halt);
        }
        if (t === "system_status" || t === "hello" || t === "sse_fallback") {
          refreshEtOffset();
        }
      } catch (err) {}
    });
  }
  _wireWsSubscribers();

  // Visibility pause is no longer needed — the WS stream pauses naturally
  // when the tab is hidden (browsers throttle WebSocket message delivery),
  // and the server's diff filter keeps wire rate low for slow fields.
})();
