/* Shared helpers for the dashboard and the phone line. No dependencies. */
const KP = (() => {
  const store = {
    get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* private mode */ } },
    del(k) { try { localStorage.removeItem(k); } catch (e) { /* ignore */ } },
  };
  let token = store.get('kp_token') || '';

  function esc(s) {
    return String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }

  function toast(msg, isErr) {
    const el = document.createElement('div');
    el.className = 'toast' + (isErr ? ' err' : '');
    el.setAttribute('role', 'status');
    el.textContent = msg;
    document.body.appendChild(el);
    setTimeout(() => el.remove(), isErr ? 6000 : 3000);
  }

  class ApiError extends Error {
    constructor(status, message, details) { super(message); this.status = status; this.details = details || []; }
  }

  async function api(method, path, body, opts = {}) {
    const headers = { 'X-Admin-Token': token };
    let payload;
    if (body !== undefined && body !== null) {
      if (typeof body === 'string' || body instanceof Blob || body instanceof ArrayBuffer) {
        payload = body;
        if (opts.contentType) headers['Content-Type'] = opts.contentType;
      } else {
        payload = JSON.stringify(body);
        headers['Content-Type'] = 'application/json';
      }
    }
    let res;
    try {
      res = await fetch(path, { method, headers, body: payload, signal: opts.signal });
    } catch (e) {
      if (e.name === 'AbortError') throw e;
      throw new ApiError(0, 'Cannot reach the server. Is it still running?');
    }
    if (res.status === 401) { showLogin(true); throw new ApiError(401, 'Admin token required'); }
    if (opts.blob) {
      if (!res.ok) throw new ApiError(res.status, 'Download failed');
      return res.blob();
    }
    const text = await res.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch (e) { data = null; }
    if (!res.ok) throw new ApiError(res.status, (data && data.error) || `Request failed (${res.status})`, data && data.details);
    return data;
  }

  async function download(path, filename) {
    const blob = await api('GET', path, null, { blob: true });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 2000);
  }

  let loginEl = null;
  function showLogin(failed) {
    if (loginEl) { if (failed) loginEl.querySelector('.msg').textContent = 'That token was not accepted.'; return; }
    loginEl = document.createElement('div');
    loginEl.className = 'overlay';
    loginEl.innerHTML = `<form class="card" aria-labelledby="lt"><h2 id="lt">Admin token</h2>
      <p class="muted small">Printed in the server console when it starts, and saved in <code>data/admin_token</code>.</p>
      <label for="tok">Token</label><input id="tok" type="password" autocomplete="current-password" required>
      <p class="msg small" style="color:var(--bad);min-height:1.2em"></p>
      <button class="primary" type="submit">Continue</button></form>`;
    document.body.appendChild(loginEl);
    const input = loginEl.querySelector('#tok');
    input.focus();
    loginEl.querySelector('form').addEventListener('submit', async (e) => {
      e.preventDefault();
      token = input.value.trim();
      try {
        await api('GET', '/api/config');
        store.set('kp_token', token);
        loginEl.remove(); loginEl = null;
        location.reload();
      } catch (err) { /* 401 handler already updated the message */ }
    });
  }

  async function boot() {
    if (!token) { showLogin(false); return null; }
    try { return await api('GET', '/api/config'); } catch (e) { if (e.status !== 401) toast(e.message, true); return null; }
  }

  function logout() { store.del('kp_token'); token = ''; location.reload(); }

  const fmt = {
    time(ts) { return ts ? new Date(ts * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }) : '-'; },
    pct(x) { return x === null || x === undefined ? '-' : Math.round(x * 100) + '%'; },
    num(x) { return x === null || x === undefined ? '-' : Number(x).toLocaleString(); },
  };
  const BRAND_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 12h2M7 7v10M11 3v18M15 8v8M19 11v2"/></svg>';

  return { api, ApiError, download, toast, esc, boot, logout, fmt, store, BRAND_SVG, get token() { return token; } };
})();
