/* Mafia - shared client helpers (no dependencies) */
(function () {
  'use strict';

  const M = {};

  // ---------- small utils ----------
  M.h = function (s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  };
  M.$ = (sel, root) => (root || document).querySelector(sel);
  M.$$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
  M.initials = function (name) {
    const parts = String(name || '?').trim().split(/\s+/);
    return ((parts[0] || '?')[0] + (parts.length > 1 ? parts[parts.length - 1][0] : '')).toUpperCase();
  };
  M.hue = function (name) {
    let h = 0; const s = String(name || '');
    for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) % 360;
    return h;
  };
  M.avatar = function (name) {
    return `<span class="avatar" style="background:hsl(${M.hue(name)} 55% 38%)">${M.h(M.initials(name))}</span>`;
  };
  M.factionClass = function (faction) {
    const f = String(faction || '').toLowerCase();
    if (f.startsWith('mafia')) return 'mafia';
    if (f.startsWith('villager')) return 'villagers';
    if (f) return 'neutral';
    return '';
  };

  // ---------- API ----------
  M.api = async function (path, opts) {
    opts = opts || {};
    const init = { method: opts.method || 'GET', headers: { 'Accept': 'application/json' }, cache: 'no-store', credentials: 'same-origin' };
    if (opts.form) {
      init.headers['Content-Type'] = 'application/x-www-form-urlencoded';
      init.body = new URLSearchParams(opts.form).toString();
    } else if (opts.json) {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(opts.json);
    }
    let resp;
    try {
      resp = await fetch(path, init);
    } catch (e) {
      const err = new Error('Connection problem - check your internet and try again');
      err.network = true;
      throw err;
    }
    let data = null;
    try { data = await resp.json(); } catch (e) { data = null; }
    if (!resp.ok || (data && data.error)) {
      const err = new Error((data && data.error) || `Request failed (${resp.status})`);
      err.status = resp.status;
      err.data = data;
      throw err;
    }
    return data || {};
  };
  M.roomApi = (room, rest) => `/api/rooms/${encodeURIComponent(room)}/${rest}`;

  // ---------- toast ----------
  let toastTimer = null;
  M.toast = function (msg, kind, ms) {
    let wrap = M.$('.toast-wrap');
    if (!wrap) { wrap = document.createElement('div'); wrap.className = 'toast-wrap'; document.body.appendChild(wrap); }
    wrap.innerHTML = `<div class="toast ${kind === 'error' ? 'error' : ''}" role="status">${M.h(msg)}</div>`;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { wrap.innerHTML = ''; }, ms || 2200);
  };

  // run an async action from a button: disables it while pending, shows errors
  M.act = async function (btn, fn) {
    if (btn && btn.disabled) return;
    const prev = btn ? btn.innerHTML : '';
    if (btn) { btn.disabled = true; }
    try {
      return await fn();
    } catch (e) {
      M.toast(e.message || 'Something went wrong', 'error', 3200);
    } finally {
      if (btn && btn.isConnected) { btn.disabled = false; if (btn.innerHTML !== prev && btn.dataset.keep !== '1') btn.innerHTML = prev; }
    }
  };

  // ---------- bottom sheet ----------
  M.sheet = function (html, opts) {
    opts = opts || {};
    M.closeSheet();
    const bd = document.createElement('div');
    bd.className = 'sheet-backdrop';
    bd.innerHTML = `<div class="sheet ${opts.cls || ''}" role="dialog" aria-modal="true"><div class="grabber"></div>${html}</div>`;
    if (!opts.sticky) bd.addEventListener('click', e => { if (e.target === bd) M.closeSheet(); });
    document.body.appendChild(bd);
    M._sheet = bd;
    M._sheetKey = opts.key || null;
    return bd.firstElementChild;
  };
  M.closeSheet = function () {
    if (M._sheet) { M._sheet.remove(); M._sheet = null; M._sheetKey = null; }
  };
  M.sheetKey = () => (M._sheet && M._sheet.isConnected ? M._sheetKey : null);

  M.confirmSheet = function (opts) {
    return new Promise(resolve => {
      const el = M.sheet(`
        <h2>${M.h(opts.title || 'Are you sure?')}</h2>
        ${opts.body ? `<p class="muted mt-8">${opts.body}</p>` : ''}
        <div class="stack mt-16">
          <button class="btn lg block ${opts.tone || 'primary'}" data-ok>${M.h(opts.ok || 'Confirm')}</button>
          <button class="btn block ghost" data-cancel>${M.h(opts.cancel || 'Cancel')}</button>
        </div>`, { key: 'confirm', cls: opts.cls });
      el.querySelector('[data-ok]').onclick = () => { M.closeSheet(); resolve(true); };
      el.querySelector('[data-cancel]').onclick = () => { M.closeSheet(); resolve(false); };
    });
  };

  // ---------- session persistence (localStorage backup of cookies) ----------
  const LS_PLAYER = 'mafia.session';
  const LS_HOST = 'mafia.host';
  const LS_NAME = 'mafia.lastName';
  function lsGet(k) { try { return JSON.parse(localStorage.getItem(k) || 'null'); } catch (e) { return null; } }
  function lsSet(k, v) { try { if (v == null) localStorage.removeItem(k); else localStorage.setItem(k, JSON.stringify(v)); } catch (e) { } }
  M.session = {
    savePlayer: (room, name, token) => { lsSet(LS_PLAYER, { room, name, token, t: Date.now() }); lsSet(LS_NAME, name); },
    player: () => lsGet(LS_PLAYER),
    clearPlayer: () => lsSet(LS_PLAYER, null),
    saveHost: (room, token) => lsSet(LS_HOST, { room, token, t: Date.now() }),
    host: () => lsGet(LS_HOST),
    clearHost: () => lsSet(LS_HOST, null),
    lastName: () => lsGet(LS_NAME) || '',
  };

  // Try to restore a player session kept in localStorage. Resolves to a redirect URL or null.
  M.tryResumePlayer = async function (onlyRoom) {
    const s = M.session.player();
    if (!s || !s.room || !s.token) return null;
    if (onlyRoom && s.room !== onlyRoom) return null;
    try {
      const d = await M.api('/api/session/resume', { method: 'POST', form: { room: s.room, token: s.token } });
      return d.redirect || '/play';
    } catch (e) {
      if (!e.network) M.session.clearPlayer();
      return null;
    }
  };
  M.tryResumeHost = async function () {
    const s = M.session.host();
    if (!s || !s.room || !s.token) return null;
    try {
      const d = await M.api('/api/session/resume', { method: 'POST', form: { host_room: s.room, host_token: s.token } });
      return d.redirect || null;
    } catch (e) {
      if (!e.network) M.session.clearHost();
      return null;
    }
  };

  // ---------- live connection: SSE with polling fallback ----------
  // onChange(): refetch state. onBuzz(): a night action was completed.
  M.live = function (room, handlers) {
    const st = { rev: null, buzz: null, es: null, pollTimer: null, connected: false, closed: false, lastRefresh: 0 };
    const setConn = ok => { st.connected = ok; handlers.onConnection && handlers.onConnection(ok); };

    function refresh() { st.lastRefresh = Date.now(); handlers.onChange && handlers.onChange(); }

    function handle(msg) {
      if (msg.closed) { st.closed = true; handlers.onClosed && handlers.onClosed(); stop(); return; }
      if (typeof msg.buzz === 'number') {
        if (st.buzz !== null && msg.buzz > st.buzz) handlers.onBuzz && handlers.onBuzz(msg.buzz - st.buzz);
        st.buzz = msg.buzz;
      }
      if (typeof msg.rev === 'number' && msg.rev !== st.rev) { st.rev = msg.rev; refresh(); }
    }

    function connect() {
      if (st.closed || !window.EventSource) return;
      try { if (st.es) st.es.close(); } catch (e) { }
      const es = new EventSource(M.roomApi(room, 'events'));
      st.es = es;
      es.onopen = () => setConn(true);
      es.onmessage = ev => { setConn(true); try { handle(JSON.parse(ev.data)); } catch (e) { } };
      es.onerror = () => { setConn(false); /* browser retries automatically */ };
    }
    function stop() { try { st.es && st.es.close(); } catch (e) { } clearInterval(st.pollTimer); }

    // Safety net: slow poll in case SSE is blocked by a proxy; fast refresh when the tab returns
    st.pollTimer = setInterval(() => {
      if (document.visibilityState !== 'visible') return;
      if (!st.connected || Date.now() - st.lastRefresh > 15000) refresh();
    }, 4000);
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') {
        refresh();
        if (!st.es || st.es.readyState === 2) connect();
      }
    });
    window.addEventListener('pageshow', e => { if (e.persisted) { refresh(); connect(); } });

    connect();
    refresh();
    return {
      // called with the buzz counter from each /state response so a buzz is never
      // missed when the event stream is unavailable (and never fires twice)
      observeBuzz: buzz => {
        if (typeof buzz !== 'number') return;
        if (st.buzz !== null && buzz > st.buzz) handlers.onBuzz && handlers.onBuzz(buzz - st.buzz);
        if (st.buzz === null || buzz > st.buzz) st.buzz = buzz;
      },
      refresh, stop,
    };
  };

  // ---------- buzz: vibrate twice (Android), haptic tick + soft double beep fallback (iPhone) ----------
  const LS_ALERTS = 'mafia.alerts';
  M.alerts = {
    enabled: () => { const v = lsGet(LS_ALERTS); return v === null ? true : !!v; },
    set: v => lsSet(LS_ALERTS, !!v),
  };
  M.canVibrate = () => typeof navigator.vibrate === 'function';

  let audioCtx = null;
  M.unlockAudio = function () {
    try {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return;
      if (!audioCtx) audioCtx = new AC();
      if (audioCtx.state === 'suspended') audioCtx.resume();
      // play a silent blip so iOS fully unlocks the context
      const o = audioCtx.createOscillator(); const g = audioCtx.createGain();
      g.gain.value = 0.0001; o.connect(g); g.connect(audioCtx.destination); o.start(); o.stop(audioCtx.currentTime + 0.02);
    } catch (e) { }
  };
  // unlock audio on the first interaction anywhere on the page
  ['pointerdown', 'touchend', 'keydown'].forEach(ev => document.addEventListener(ev, function once() { M.unlockAudio(); }, { once: true, passive: true, capture: true }));

  function beep(at, freq) {
    const o = audioCtx.createOscillator(); const g = audioCtx.createGain();
    o.type = 'sine'; o.frequency.value = freq;
    g.gain.setValueAtTime(0.0001, at);
    g.gain.exponentialRampToValueAtTime(0.12, at + 0.015);
    g.gain.exponentialRampToValueAtTime(0.0001, at + 0.16);
    o.connect(g); g.connect(audioCtx.destination); o.start(at); o.stop(at + 0.18);
  }
  function iosHaptic() {
    // Safari 18+ gives a haptic tick when a switch-style checkbox is toggled
    try {
      const label = document.createElement('label');
      label.style.display = 'none';
      const input = document.createElement('input');
      input.type = 'checkbox'; input.setAttribute('switch', '');
      label.appendChild(input);
      document.body.appendChild(label);
      label.click();
      label.remove();
    } catch (e) { }
  }

  M.buzz = function (opts) {
    opts = opts || {};
    if (!opts.force && !M.alerts.enabled()) return;
    let vibrated = false;
    if (M.canVibrate()) {
      try { vibrated = navigator.vibrate([200, 120, 200]); } catch (e) { vibrated = false; }
    }
    if (!vibrated) {
      iosHaptic(); setTimeout(iosHaptic, 320);
      if (audioCtx && audioCtx.state !== 'closed') {
        try { const t = audioCtx.currentTime + 0.02; beep(t, 660); beep(t + 0.3, 660); } catch (e) { }
      }
    }
    // visual pulse too (useful for the host)
    const f = document.createElement('div'); f.className = 'buzz-flash'; document.body.appendChild(f);
    setTimeout(() => f.remove(), 1000);
  };

  // ---------- keep the screen awake during a game ----------
  let wakeLock = null, wantWake = false;
  M.keepAwake = async function (on) {
    wantWake = !!on;
    try {
      if (on && 'wakeLock' in navigator && !wakeLock && document.visibilityState === 'visible') {
        wakeLock = await navigator.wakeLock.request('screen');
        wakeLock.addEventListener('release', () => { wakeLock = null; });
      } else if (!on && wakeLock) {
        await wakeLock.release(); wakeLock = null;
      }
    } catch (e) { wakeLock = null; }
  };
  document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible' && wantWake) M.keepAwake(true); });

  // ---------- share / copy ----------
  M.copy = async function (text) {
    try { await navigator.clipboard.writeText(text); return true; }
    catch (e) {
      const ta = document.createElement('textarea'); ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
      document.body.appendChild(ta); ta.select();
      let ok = false; try { ok = document.execCommand('copy'); } catch (e2) { }
      ta.remove(); return ok;
    }
  };
  M.share = async function (url, title) {
    if (navigator.share) {
      try { await navigator.share({ title: title || 'Join my Mafia game', url }); return 'shared'; }
      catch (e) { if (e && e.name === 'AbortError') return 'cancelled'; }
    }
    return (await M.copy(url)) ? 'copied' : 'failed';
  };

  // ---------- chat widget ----------
  // container: element; opts: {room, me, roleOf: name=>role|null}
  M.chat = function (container, opts) {
    container.innerHTML = `
      <div class="chat-log" data-log><div class="empty" data-empty>No messages yet - say hi 👋</div></div>
      <form class="input-row mt-8" data-form autocomplete="off">
        <input class="input" data-input maxlength="300" placeholder="Message…" enterkeyhint="send" />
        <button class="btn primary" type="submit">Send</button>
      </form>`;
    const log = container.querySelector('[data-log]');
    const input = container.querySelector('[data-input]');
    const seen = new Set(); const pending = {};
    let es = null;

    function line(m, isPending) {
      const el = document.createElement('div');
      const system = m.sender === 'SYSTEM' || m.sender === 'Server';
      el.className = 'chat-msg' + (system ? ' system' : '') + (isPending ? ' pending' : '');
      if (system) { el.textContent = m.text; return el; }
      const role = opts.roleOf ? opts.roleOf(m.sender) : null;
      el.innerHTML = `<span class="who" style="color:${M.h(m.color || `hsl(${M.hue(m.sender)} 80% 65%)`)}">${M.h(m.sender)}</span>${role ? `<span class="tag">${M.h(role)}</span>` : ''}<span>${M.h(m.text)}</span>`;
      return el;
    }
    function add(m) {
      if (!m) return;
      if (m.type === 'return') return;
      if (m.client_id && pending[m.client_id]) {
        pending[m.client_id].classList.remove('pending'); delete pending[m.client_id];
        if (m.id) seen.add(m.id); return;
      }
      if (m.id && seen.has(m.id)) return;
      if (m.id) seen.add(m.id);
      const empty = log.querySelector('[data-empty]'); if (empty) empty.remove();
      const near = log.scrollHeight - log.scrollTop - log.clientHeight < 60;
      log.appendChild(line(m));
      if (near) log.scrollTop = log.scrollHeight;
      if (opts.onMessage) opts.onMessage(m);
    }
    container.querySelector('[data-form]').addEventListener('submit', async e => {
      e.preventDefault();
      const text = input.value.trim(); if (!text) return;
      input.value = '';
      const cid = 'c' + Date.now().toString(36) + Math.random().toString(36).slice(2, 7);
      const el = line({ sender: opts.me || 'You', text }, true);
      const empty = log.querySelector('[data-empty]'); if (empty) empty.remove();
      pending[cid] = el; log.appendChild(el); log.scrollTop = log.scrollHeight;
      try { await M.api(M.roomApi(opts.room, 'chat'), { method: 'POST', form: { message: text, client_id: cid } }); }
      catch (err) { el.remove(); delete pending[cid]; M.toast(err.message, 'error'); input.value = text; }
    });
    function start() {
      if (es) return;
      es = new EventSource(M.roomApi(opts.room, 'chat/stream'));
      es.onmessage = ev => { try { const p = JSON.parse(ev.data); (p.messages || []).forEach(add); if (p.message) add(p.message); } catch (e) { } };
    }
    function stop() { if (es) { es.close(); es = null; } }
    start();
    return { stop, start, rerender() { /* roles may have changed */ } };
  };

  // service worker: kept tiny; never caches pages. Served from /sw.js (scope "/") so it can
  // receive the host's push notifications; the old /static/ registration is removed.
  M.swReady = null;
  if ('serviceWorker' in navigator) {
    M.swReady = navigator.serviceWorker.register('/sw.js', { scope: '/' })
      .then(() => navigator.serviceWorker.getRegistrations())
      .then(regs => { regs.forEach(r => { if (r.active && /\/static\/sw\.js$/.test(r.active.scriptURL)) r.unregister(); }); })
      .then(() => navigator.serviceWorker.ready)
      .catch(() => null);
  }

  // ---------- host who is also a player: "My role | Host" tabs in the top bar ----------
  // opts: { room, active: 'play'|'host', show: bool, ping: { play: bool, host: bool } }
  M.modeTabs = function (opts) {
    const bar = document.querySelector('.topbar');
    if (!bar) return;
    let nav = document.getElementById('modeTabs');
    if (!opts.show) { if (nav) nav.remove(); return; }
    if (!nav) {
      nav = document.createElement('nav');
      nav.id = 'modeTabs'; nav.className = 'mode-tabs'; nav.setAttribute('aria-label', 'Switch view');
      bar.appendChild(nav);
    }
    const ping = opts.ping || {};
    const tab = (key, href, label) => `<a href="${href}" class="${opts.active === key ? 'active' : ''}" ${opts.active === key ? 'aria-current="page"' : ''}>${label}${ping[key] && opts.active !== key ? '<span class="ping" aria-label="needs you"></span>' : ''}</a>`;
    const html = tab('play', '/play', '🎭 My role') + tab('host', `/host/${encodeURIComponent(opts.room)}`, '🎬 Host');
    if (nav.innerHTML !== html) nav.innerHTML = html;
  };

  // ---------- host night alerts via Web Push ----------
  // iPhone: only works once the site is added to the Home Screen and opened from there.
  function b64ToBytes(b64) {
    const pad = '='.repeat((4 - b64.length % 4) % 4);
    const raw = atob((b64 + pad).replace(/-/g, '+').replace(/_/g, '/'));
    return Uint8Array.from(raw, c => c.charCodeAt(0));
  }
  M.push = {
    isStandalone: () => window.navigator.standalone === true || (window.matchMedia && matchMedia('(display-mode: standalone)').matches),
    isIOS: () => /iPad|iPhone|iPod/.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1),
    supported: () => 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window,
    // 'unsupported' | 'needs-install' | 'denied' | 'off' | 'on'
    async status() {
      if (!M.push.supported()) return (M.push.isIOS() && !M.push.isStandalone()) ? 'needs-install' : 'unsupported';
      if (Notification.permission === 'denied') return 'denied';
      const reg = await M.swReady;
      const sub = reg && await reg.pushManager.getSubscription();
      return sub && Notification.permission === 'granted' ? 'on' : 'off';
    },
    async _send(room, sub, unsubscribe) {
      return M.api(M.roomApi(room, 'push-subscribe'), { method: 'POST', json: { subscription: sub.toJSON(), unsubscribe: !!unsubscribe } });
    },
    // must be called from a tap (iOS only shows the permission prompt after a user gesture)
    async enable(room) {
      if (!M.push.supported()) throw new Error(M.push.isIOS() ? 'Add this site to your Home Screen and open it from there first.' : 'This browser can’t show notifications.');
      const perm = await Notification.requestPermission();
      if (perm !== 'granted') throw new Error('Notifications were not allowed. Turn them on in Settings › Notifications › Mafia.');
      const reg = await M.swReady;
      if (!reg) throw new Error('Could not start the background service. Reload and try again.');
      const k = await (await fetch('/api/push/key')).json();
      if (!k.enabled || !k.publicKey) throw new Error('Push notifications are not configured on this server.');
      let sub = await reg.pushManager.getSubscription();
      if (!sub) sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64ToBytes(k.publicKey) });
      await M.push._send(room, sub);
      return sub;
    },
    async disable(room) {
      const reg = await M.swReady;
      const sub = reg && await reg.pushManager.getSubscription();
      if (!sub) return;
      try { await M.push._send(room, sub, true); } catch (e) { }
      await sub.unsubscribe();
    },
    // re-register an existing subscription with the server (rooms live in memory, so a
    // server restart or a new room forgets it); silent, no prompt.
    async sync(room) {
      try {
        if (!M.push.supported() || Notification.permission !== 'granted') return false;
        const reg = await M.swReady;
        const sub = reg && await reg.pushManager.getSubscription();
        if (!sub) return false;
        await M.push._send(room, sub);
        return true;
      } catch (e) { return false; }
    },
    test: room => M.api(M.roomApi(room, 'push-test'), { method: 'POST' }),
  };

  window.Mafia = M;
})();
