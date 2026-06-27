/* ── algo.js — System status + force exit only ── */

function algoForceExit(pct) {
  if (!confirm('Force exit ' + pct + '% of position?')) return;
  fetch('/api/algo/force-exit', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({pct: pct}),
  }).then(r => r.json()).then(d => {
    showToast('Exit ' + pct + '% submitted', 'info');
  }).catch(() => showToast('Exit failed', 'error'));
}

function showToast(msg, type) {
  var c = document.getElementById('toast-container');
  if (!c) return;
  var t = document.createElement('div');
  t.className = 'toast toast-' + (type || 'info');
  t.textContent = msg;
  c.appendChild(t);
  setTimeout(function() { t.style.opacity = '0'; setTimeout(function() { t.remove(); }, 300); }, 3000);
}

function pollStatus() {
  fetch('/api/algo/status')
    .then(function(r) { return r.json(); })
    .then(function(d) {
      var pill = document.getElementById('algo-online');
      if (pill) {
        pill.textContent = 'ONLINE';
        pill.className = 'algo-online-pill online';
      }

      setStatus('algo-engine-state', d.paper_mode ? 'PAPER' : 'LIVE',
                d.paper_mode ? 'amber' : 'red');
      setStatus('algo-classifier-state',
                d.day_classified ? (d.day_prob !== null ? 'PROB ' + (d.day_prob * 100).toFixed(0) + '%' : 'DONE') : 'WAITING');
      setStatus('algo-scanner-state',
                d.entry_fired ? 'FIRED' : (d.day_classified ? 'SCANNING' : 'IDLE'));
      setStatus('algo-position-state',
                d.position_active ? 'ACTIVE' : 'NONE',
                d.position_active ? 'green' : '');

      var tradeEl = document.getElementById('algo-active-trade');
      var noPos = document.getElementById('algo-no-position');
      if (d.position_active) {
        if (tradeEl) tradeEl.style.display = '';
        if (noPos) noPos.style.display = 'none';
      } else {
        if (tradeEl) tradeEl.style.display = 'none';
        if (noPos) noPos.style.display = '';
      }
    })
    .catch(function() {
      var pill = document.getElementById('algo-online');
      if (pill) { pill.textContent = 'OFFLINE'; pill.className = 'algo-online-pill'; }
    });
}

function setStatus(id, text, color) {
  var el = document.getElementById(id);
  if (!el) return;
  el.textContent = text;
  el.className = 'algo-status-val' + (color ? ' ' + color : '');
}

setInterval(pollStatus, 3000);
pollStatus();
