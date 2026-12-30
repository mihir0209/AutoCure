/* ═══════════════════════════════════════════════════════
   AutoCure Dashboard – app.js
   Global WebSocket manager, toast notifications, helpers
   ═══════════════════════════════════════════════════════ */

// ─── WebSocket Manager ───────────────────────────────

class DashboardWS {
  constructor() {
    this.ws = null;
    this.handlers = [];
    this.baseDelay = 2000;
    this.delay = this.baseDelay;
    this.maxDelay = 30000;
  }

  connect() {
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const url = `${proto}//${location.host}/ws/dashboard`;
    try { this.ws = new WebSocket(url); } catch(e) { this._reconnect(); return; }

    this.ws.onopen = () => {
      this.delay = this.baseDelay;
      this._setStatus(true);
    };
    this.ws.onmessage = (ev) => {
      try {
        const data = JSON.parse(ev.data);
        this.handlers.forEach(fn => { try { fn(data); } catch(e) { console.warn('[WS] handler error', e); } });
      } catch(e) { /* ignore parse errors */ }
    };
    this.ws.onclose = () => { this._setStatus(false); this._reconnect(); };
    this.ws.onerror = () => { this._setStatus(false); };
  }

  onMessage(fn) { this.handlers.push(fn); }

  _reconnect() {
    setTimeout(() => { this.delay = Math.min(this.delay * 1.5, this.maxDelay); this.connect(); }, this.delay);
  }

  _setStatus(ok) {
    const el = document.getElementById('wsStatus');
    if (!el) return;
    el.className = 'ws-status ' + (ok ? 'connected' : 'disconnected');
    const span = el.querySelector('span');
    if (span) span.textContent = ok ? 'Live' : 'Reconnecting...';
  }
}

// ─── Toast Notifications ─────────────────────────────

const TOAST_ICONS = {
  info:    'ph-info',
  success: 'ph-check-circle',
  warning: 'ph-warning',
  error:   'ph-x-circle',
};

function showToast(message, type, duration) {
  type = type || 'info';
  duration = duration || 4000;
  const c = document.getElementById('toastContainer');
  if (!c) return;
  const t = document.createElement('div');
  t.className = 'toast toast-' + type;
  t.innerHTML = '<i class="ph ' + (TOAST_ICONS[type]||TOAST_ICONS.info) + '"></i><span>' + escapeHtml(message) + '</span>';
  c.appendChild(t);
  requestAnimationFrame(function() { t.classList.add('show'); });
  setTimeout(function() { t.classList.remove('show'); setTimeout(function(){ t.remove(); }, 300); }, duration);
}

// ─── Utility Functions ───────────────────────────────

function escapeHtml(s) {
  var d = document.createElement('div');
  d.textContent = s || '';
  return d.innerHTML;
}

function serverDate(iso) {
  // Older reports saved UTC timestamps without an offset.
  return new Date(/(Z|[+-]\d{2}:?\d{2})$/i.test(iso) ? iso : iso + 'Z');
}

function timeAgo(iso) {
  if (!iso) return '';
  var d = serverDate(iso);
  var s = (Date.now() - d.getTime()) / 1000;
  if (s < 60) return 'just now';
  if (s < 3600) return Math.floor(s/60) + 'm ago';
  if (s < 86400) return Math.floor(s/3600) + 'h ago';
  return Math.floor(s/86400) + 'd ago';
}

function formatTime(iso) {
  if (!iso) return '';
  try {
    var d = serverDate(iso);
    return d.toLocaleTimeString();
  } catch(e) { return iso; }
}

function formatDate(iso) {
  if (!iso) return '';
  try {
    var d = serverDate(iso);
    return d.toLocaleDateString() + ' ' + d.toLocaleTimeString();
  } catch(e) { return iso; }
}

async function copyToClipboard(text, btn) {
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
    } else {
      return showToast('Clipboard unavailable. Select the text and copy it manually.', 'warning');
    }
  } catch (err) {
    return showToast('Copy failed. Select the text and copy it manually.', 'warning');
  }
  if (btn && !btn.disabled) {
    var orig = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = '<i class="ph ph-check"></i> Copied';
    setTimeout(function() { btn.innerHTML = orig; btn.disabled = false; }, 2000);
  }
  showToast('Copied to clipboard', 'success');
}

async function api(url, opts = {}) {
  const headers = Object.assign({ 'Content-Type': 'application/json' }, opts.headers);
  const method = ((opts.method || 'GET') + '').toUpperCase();
  if (['GET', 'HEAD', 'OPTIONS'].indexOf(method) === -1 && !opts.headers?.['X-CSRF-Token'] && !opts.headers?.['x-csrf-token']) {
    var csrf = '';
    document.cookie.split('; ').forEach(function(pair) {
      var parts = pair.split('=');
      if (parts[0] === 'csrf_token') csrf = decodeURIComponent(parts.slice(1).join('='));
    });
    try {
      var target = new URL(url, location.href);
      if (csrf && target.origin === location.origin) headers['X-CSRF-Token'] = csrf;
    } catch (e) { /* leave request unchanged for malformed URLs */ }
  }
  const response = await fetch(url, { ...opts, headers });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    const error = new Error('HTTP ' + response.status);
    error.status = response.status;
    error.detail = typeof body?.detail === 'string' ? body.detail : '';
    throw error;
  }
  return response.json();
}

// ─── Global Instance ─────────────────────────────────

var dashboardWS = new DashboardWS();

document.addEventListener('DOMContentLoaded', function() {
  // Auto-connect on authenticated pages (not login)
  if (!document.querySelector('.login-body')) {
    dashboardWS.connect();
  }
});
