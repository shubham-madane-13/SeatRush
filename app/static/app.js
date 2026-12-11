'use strict';
/* SeatRush single-page app: login/sign-up (OTP) -> home (3 events) -> seat selection -> pay.
   All user-provided text goes through textContent (the h() helper), never innerHTML. */

const root = document.getElementById('app');
const S = { cfg: null, user: null, events: null, hall: null, seatInfo: {} };
let cleanup = () => {};      // stops timers of the page we are leaving
let renderToken = 0;         // lets slow async renders notice they were superseded

// ------------------------------------------------------------------ helpers
function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (k === 'text') el.textContent = v;
    else el.setAttribute(k, v === true ? '' : v);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid.nodeType ? kid : document.createTextNode(kid));
  return el;
}
const inr = n => '₹' + Number(n).toLocaleString('en-IN');
const sleep = ms => new Promise(r => setTimeout(r, ms));
const mmss = s => `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;

async function api(method, path, body) {
  for (let i = 0; i < 6; i++) {
    let r;
    try {
      r = await fetch(path, { method, headers: body ? { 'Content-Type': 'application/json' } : {},
                              body: body ? JSON.stringify(body) : undefined });
    } catch { return { status: 0, data: { detail: 'cannot reach the server' } }; }
    if (r.status === 429 && (await r.clone().json().catch(() => ({}))).detail === 'rate limited') {
      await sleep(250 * (i + 1)); continue;           // polite back-off when we hit the rate limiter
    }
    return { status: r.status, data: await r.json().catch(() => ({})) };
  }
  return { status: 429, data: { detail: 'rate limited - slow down a little' } };
}
function toast(text) {
  document.querySelector('.toast')?.remove();
  const t = h('div', { class: 'toast', text }); document.body.append(t); setTimeout(() => t.remove(), 3200);
}
function show(el) { cleanup(); cleanup = () => {}; root.replaceChildren(el); }

// ------------------------------------------------------------------- router
const go = hash => { if (location.hash === hash) route(); else location.hash = hash; };
window.addEventListener('hashchange', route);

async function route() {
  const token = ++renderToken;
  if (!S.cfg) S.cfg = (await api('GET', '/config')).data;
  if (S.user === null) { const r = await api('GET', '/auth/me'); S.user = r.status === 200 ? r.data.user : false; }
  const path = location.hash.replace(/^#/, '') || '/';
  const [, page, a, b] = path.split('/');
  const authPage = ['login', 'signup', 'forgot', 'login-code'].includes(page);
  if (!S.user && !authPage) return go('#/login');
  if (S.user && (authPage || !page)) return go('#/home');
  if (token !== renderToken) return;
  if (page === 'login') return viewLogin();
  if (page === 'signup') return viewSignup();
  if (page === 'forgot') return viewForgot();
  if (page === 'login-code') return viewLoginCode();
  if (page === 'home') return viewHome();
  if (page === 'bookings') return viewBookings();
  if (page === 'event') return viewEvent(a, b, token);
  go('#/home');
}

async function logout() {
  await api('POST', '/auth/logout'); S.user = false; go('#/login');
}

function topbar() {
  return h('div', { class: 'topbar' },
    h('a', { class: 'brand', href: '#/home', text: 'SeatRush' }),
    h('span', { class: 'who', text: `Hi, ${S.user.first_name}` }),
    h('a', { class: 'linkbtn', href: '#/bookings', text: 'My bookings' }),
    h('button', { class: 'linkbtn', onclick: logout, text: 'Log out' }));
}

// --------------------------------------------------------------------- login
function viewLogin() {
  const err = h('div', { class: 'err', role: 'alert' });
  const email = h('input', { type: 'email', id: 'email', autocomplete: 'username', required: true, autofocus: true });
  const pw = h('input', { type: 'password', id: 'password', autocomplete: 'current-password', required: true });
  const btn = h('button', { class: 'btn block', type: 'submit', text: 'Log in' });
  const form = h('form', { onsubmit: async e => {
    e.preventDefault(); err.textContent = ''; btn.disabled = true;
    const { status, data } = await api('POST', '/auth/login', { email: email.value, password: pw.value });
    btn.disabled = false;
    if (status === 200) { S.user = data.user; go('#/home'); } else err.textContent = data.detail || 'login failed';
  } },
    h('label', { for: 'email', text: 'Email' }), email,
    h('label', { for: 'password', text: 'Password' }), pw, err, btn);
  show(h('div', { class: 'authwrap' }, h('div', { class: 'authcard' },
    h('span', { class: 'brand', text: 'SeatRush' }),
    h('h1', { text: 'Welcome back' }), h('p', { class: 'sub', text: 'Log in to book your seats.' }), form,
    h('div', { class: 'switch' }, h('a', { href: '#/forgot', text: 'Forgot password?' }), '  ·  ',
      h('a', { href: '#/login-code', text: 'Email me a login code' })),
    h('div', { class: 'switch', style: 'margin-top:8px' }, 'New here? ', h('a', { href: '#/signup', text: 'Create an account' })))));
}

// ------------------------------------------------------------------- sign-up
const signup = { step: 1, first: '', last: '', email: '', token: '' };

function viewSignup() {
  const steps = h('div', { class: 'steps' }, [1, 2, 3].map(i => h('i', { class: i <= signup.step ? 'on' : '' })));
  const body = signup.step === 1 ? signupStep1() : signup.step === 2 ? signupStep2() : signupStep3();
  show(h('div', { class: 'authwrap' }, h('div', { class: 'authcard' },
    h('span', { class: 'brand', text: 'SeatRush' }), steps, body,
    h('div', { class: 'switch' }, 'Already have an account? ', h('a', { href: '#/login', text: 'Log in' })))));
}
function redraw() { viewSignup(); }

function signupStep1() {
  const err = h('div', { class: 'err', role: 'alert' });
  const first = h('input', { type: 'text', id: 'first', value: signup.first, autocomplete: 'given-name', required: true, maxlength: 50 });
  const last = h('input', { type: 'text', id: 'last', value: signup.last, autocomplete: 'family-name', required: true, maxlength: 50 });
  const email = h('input', { type: 'email', id: 'email', value: signup.email, autocomplete: 'email', required: true });
  const btn = h('button', { class: 'btn block', type: 'submit', text: 'Send verification code' });
  return h('form', { onsubmit: async e => {
    e.preventDefault(); err.textContent = ''; btn.disabled = true;
    const { status, data } = await api('POST', '/auth/signup', { first_name: first.value, last_name: last.value, email: email.value });
    btn.disabled = false;
    if (status !== 200) { err.textContent = data.detail || 'could not sign up'; return; }
    Object.assign(signup, { first: first.value.trim(), last: last.value.trim(), email: data.email, step: 2, cooldown: Date.now() + data.resend_in * 1000 });
    redraw();
  } },
    h('h1', { text: 'Create your account' }), h('p', { class: 'sub', text: "Tell us who you are; we'll email you a code." }),
    h('div', { class: 'row2' },
      h('div', {}, h('label', { for: 'first', text: 'First name' }), first),
      h('div', {}, h('label', { for: 'last', text: 'Last name' }), last)),
    h('label', { for: 'email', text: 'Email address' }), email, err, h('div', { style: 'height:8px' }), btn);
}

// One "we emailed you a code" form for every flow.
//   o = { email, cooldown (ms timestamp), resend(): {status,data}, verify(otp): {status,data},
//         onVerified(data), onBack(), verifyLabel }
function otpForm(o) {
  const err = h('div', { class: 'err', role: 'alert' });
  const otp = h('input', { type: 'text', id: 'otp', class: 'otp', inputmode: 'numeric', maxlength: 6, autocomplete: 'one-time-code', placeholder: '••••••', required: true, autofocus: true });
  otp.addEventListener('input', () => { otp.value = otp.value.replace(/\D/g, '').slice(0, 6); });
  const btn = h('button', { class: 'btn block', type: 'submit', text: o.verifyLabel || 'Verify code' });
  const resend = h('button', { class: 'linkbtn', type: 'button' });
  const tick = () => {
    const left = Math.max(0, Math.ceil((o.cooldown - Date.now()) / 1000));
    resend.disabled = left > 0; resend.textContent = left > 0 ? `Resend code in ${left}s` : 'Resend code';
  };
  tick(); const timer = setInterval(tick, 500); cleanup = () => clearInterval(timer);
  resend.onclick = async () => {
    err.textContent = ''; err.className = 'err';
    const { status, data } = await o.resend();
    if (status === 200) { o.cooldown = Date.now() + data.resend_in * 1000; err.className = 'err ok'; err.textContent = 'A new code is on its way.'; tick(); }
    else err.textContent = data.detail || 'could not resend';
  };
  return h('form', { onsubmit: async e => {
    e.preventDefault(); err.textContent = ''; err.className = 'err'; btn.disabled = true;
    const { status, data } = await o.verify(otp.value);
    btn.disabled = false;
    if (status !== 200) { err.textContent = data.detail || 'verification failed'; return; }
    clearInterval(timer); o.onVerified(data);
  } },
    h('h1', { text: 'Check your email' }),
    h('p', { class: 'sub' }, 'We sent a 6-digit code to ', h('b', { text: o.email }), '.'),
    S.cfg.mail_mode === 'console' && h('p', { class: 'hint', text: 'Developer mode: no mail server is configured, so the code is printed in the server terminal window.' }),
    h('label', { for: 'otp', text: 'Verification code' }), otp, err, h('div', { style: 'height:8px' }), btn,
    h('div', { class: 'switch' }, resend, ' · ', h('button', { class: 'linkbtn', type: 'button', text: 'Change email', onclick: o.onBack })));
}

function authCard(title, ...kids) {
  show(h('div', { class: 'authwrap' }, h('div', { class: 'authcard' }, h('span', { class: 'brand', text: 'SeatRush' }), ...kids,
    h('div', { class: 'switch' }, h('a', { href: '#/login', text: '← Back to log in' })))));
}

function emailForm({ title, sub, button, onSubmit }) {
  const err = h('div', { class: 'err', role: 'alert' });
  const email = h('input', { type: 'email', id: 'email', autocomplete: 'email', required: true, autofocus: true });
  const btn = h('button', { class: 'btn block', type: 'submit', text: button });
  return h('form', { onsubmit: async e => {
    e.preventDefault(); err.textContent = ''; btn.disabled = true;
    const { status, data } = await onSubmit(email.value);
    btn.disabled = false;
    if (status !== 200) err.textContent = data.detail || 'something went wrong';
  } }, h('h1', { text: title }), h('p', { class: 'sub', text: sub }),
    h('label', { for: 'email', text: 'Email address' }), email, err, h('div', { style: 'height:8px' }), btn);
}

function signupStep2() {
  return otpForm({
    email: signup.email, cooldown: signup.cooldown,
    resend: async () => { const r = await api('POST', '/auth/resend-otp', { email: signup.email }); if (r.status === 200) signup.cooldown = Date.now() + r.data.resend_in * 1000; return r; },
    verify: otp => api('POST', '/auth/verify-otp', { email: signup.email, otp }),
    onVerified: data => { signup.token = data.token; signup.step = 3; redraw(); },
    onBack: () => { signup.step = 1; redraw(); } });
}

// ------------------------------------------------------- log in with a code
const loginCode = { step: 1, email: '', cooldown: 0 };
function viewLoginCode() {
  if (loginCode.step === 1) {
    return authCard('', emailForm({ title: 'Log in with a code', sub: "We'll email you a 6-digit code - no password needed.", button: 'Email me a code',
      onSubmit: async email => {
        const r = await api('POST', '/auth/login-code/request', { email });
        if (r.status === 200) { Object.assign(loginCode, { step: 2, email: r.data.email, cooldown: Date.now() + r.data.resend_in * 1000 }); viewLoginCode(); }
        return r; } }));
  }
  authCard('', otpForm({
    email: loginCode.email, cooldown: loginCode.cooldown, verifyLabel: 'Log in',
    resend: async () => { const r = await api('POST', '/auth/login-code/request', { email: loginCode.email }); if (r.status === 200) loginCode.cooldown = Date.now() + r.data.resend_in * 1000; return r; },
    verify: otp => api('POST', '/auth/login-code/verify', { email: loginCode.email, otp }),
    onVerified: data => { S.user = data.user; Object.assign(loginCode, { step: 1, email: '' }); go('#/home'); },
    onBack: () => { loginCode.step = 1; viewLoginCode(); } }));
}

// --------------------------------------------------------- forgot password
const forgot = { step: 1, email: '', cooldown: 0, token: '' };
function viewForgot() {
  if (forgot.step === 1) {
    return authCard('', emailForm({ title: 'Forgot your password?', sub: "Enter your email and we'll send a code to reset it.", button: 'Send reset code',
      onSubmit: async email => {
        const r = await api('POST', '/auth/forgot-password', { email });
        if (r.status === 200) { Object.assign(forgot, { step: 2, email: r.data.email, cooldown: Date.now() + r.data.resend_in * 1000 }); viewForgot(); }
        return r; } }));
  }
  if (forgot.step === 2) {
    return authCard('', otpForm({
      email: forgot.email, cooldown: forgot.cooldown,
      resend: async () => { const r = await api('POST', '/auth/forgot-password', { email: forgot.email }); if (r.status === 200) forgot.cooldown = Date.now() + r.data.resend_in * 1000; return r; },
      verify: otp => api('POST', '/auth/reset/verify', { email: forgot.email, otp }),
      onVerified: data => { forgot.token = data.token; forgot.step = 3; viewForgot(); },
      onBack: () => { forgot.step = 1; viewForgot(); } }));
  }
  const err = h('div', { class: 'err', role: 'alert' });
  const pw = h('input', { type: 'password', id: 'pw', autocomplete: 'new-password', required: true, minlength: 8, autofocus: true });
  const pw2 = h('input', { type: 'password', id: 'pw2', autocomplete: 'new-password', required: true, minlength: 8 });
  const btn = h('button', { class: 'btn block', type: 'submit', text: 'Save new password' });
  authCard('', h('form', { onsubmit: async e => {
    e.preventDefault(); err.textContent = '';
    if (pw.value !== pw2.value) { err.textContent = 'Passwords do not match.'; return; }
    btn.disabled = true;
    const { status, data } = await api('POST', '/auth/reset-password', { token: forgot.token, password: pw.value, confirm_password: pw2.value });
    btn.disabled = false;
    if (status === 200) { Object.assign(forgot, { step: 1, email: '', token: '' }); toast('Password changed. Please log in.'); go('#/login'); }
    else { err.textContent = data.detail || 'could not reset password'; if (/expired/.test(err.textContent)) forgot.step = 1; }
  } },
    h('h1', { text: 'Choose a new password' }), h('p', { class: 'sub', text: 'You will be logged out on all devices.' }),
    h('label', { for: 'pw', text: 'New password' }), pw, h('label', { for: 'pw2', text: 'Confirm new password' }), pw2,
    h('p', { class: 'hint', text: 'At least 8 characters, with a letter and a number.' }), err, btn));
}

function signupStep3() {
  const err = h('div', { class: 'err', role: 'alert' });
  const pw = h('input', { type: 'password', id: 'pw', autocomplete: 'new-password', required: true, minlength: 8, autofocus: true });
  const pw2 = h('input', { type: 'password', id: 'pw2', autocomplete: 'new-password', required: true, minlength: 8 });
  const toggle = h('input', { type: 'checkbox', id: 'showpw', onchange: e => { pw.type = pw2.type = e.target.checked ? 'text' : 'password'; } });
  const btn = h('button', { class: 'btn block', type: 'submit', text: 'Create account' });
  return h('form', { onsubmit: async e => {
    e.preventDefault(); err.textContent = '';
    if (pw.value !== pw2.value) { err.textContent = 'Passwords do not match.'; return; }
    btn.disabled = true;
    const { status, data } = await api('POST', '/auth/set-password', { token: signup.token, password: pw.value, confirm_password: pw2.value });
    btn.disabled = false;
    if (status === 200) { S.user = data.user; Object.assign(signup, { step: 1, first: '', last: '', email: '', token: '' }); go('#/home'); }
    else { err.textContent = data.detail || 'could not create account'; if (/expired/.test(err.textContent)) { signup.step = 1; } }
  } },
    h('h1', { text: 'Set your password' }), h('p', { class: 'sub', text: 'Email verified. Now choose a password.' }),
    h('label', { for: 'pw', text: 'New password' }), pw,
    h('label', { for: 'pw2', text: 'Confirm new password' }), pw2,
    h('div', { class: 'pwline' }, toggle, h('label', { for: 'showpw', style: 'margin:0;font-weight:400', text: 'Show passwords' })),
    h('p', { class: 'hint', text: 'At least 8 characters, with a letter and a number.' }), err, btn);
}

// ---------------------------------------------------------------------- home
async function loadCatalog() {
  if (!S.events) S.events = (await api('GET', '/events')).data.events;
  if (!S.hall) {
    S.hall = (await api('GET', '/hall')).data;
    for (const t of S.hall.tiers) for (const r of t.rows) r.blocks.forEach((blk, b) => blk.forEach((s, i) => {
      S.seatInfo[s.id] = { row: r.row, block: b, pos: r.blocks.slice(0, b).reduce((n, x) => n + x.length, 0) + i, price: t.price };
    }));
  }
}

async function viewHome() {
  await loadCatalog();
  show(h('div', {}, topbar(), h('div', { class: 'page' },
    h('h1', { text: 'What would you like to see?' }),
    h('div', { class: 'hint', text: 'Pick an event, choose a show, then pick up to 10 seats side by side.' }),
    h('div', { class: 'cards' }, S.events.map(ev => h('div', { class: 'event' },
      h('div', { class: 'poster', style: `background:linear-gradient(135deg,${ev.accent},#111827)`, text: ev.title }),
      h('div', { class: 'body' },
        h('div', {}, h('span', { class: 'tag', text: ev.kind }), h('span', { class: 'tag', text: ev.language })),
        h('div', { text: ev.blurb }),
        h('div', { class: 'hint', text: `${ev.venue}` }),
        h('div', { class: 'hint', text: ev.date }),
        h('div', { class: 'times', text: 'Shows: ' + ev.shows.map(s => s.time).join(' · ') }),
        h('button', { class: 'btn', text: 'Book tickets', onclick: () => go(`#/event/${ev.id}`) }))))))));
}

async function viewBookings() {
  const { data } = await api('GET', '/bookings/mine');
  const orders = data.orders || [];
  show(h('div', {}, topbar(), h('div', { class: 'page' }, h('h1', { text: 'My bookings' }),
    orders.length ? orders.map(o => h('div', { class: 'order' },
      h('div', {}, h('b', { text: o.event }), h('div', { text: `${o.date} · ${o.time}` }), h('div', { class: 'hint', text: o.venue }),
        h('div', { text: `Seats: ${o.seats.join(', ')}` })),
      h('div', {}, h('div', { class: 'hint', text: `Booking ${o.order_id}` }), h('b', { text: inr(o.total) }))))
      : h('p', { class: 'hint', text: 'No bookings yet.' }),
    h('p', {}, h('a', { href: '#/home', text: '← Back to events' })))));
}

// ------------------------------------------------------- waiting room (queue)
async function ensureAdmitted(token) {
  if (!S.cfg.queue_enabled) return true;
  let st = (await api('GET', '/queue/status')).data;
  if (st.state === 'admitted') return true;
  const title = h('h3', { text: "You're in the waiting room" });
  const pos = h('div', { class: 'big', text: '…' });
  const box = h('div', { class: 'overlay' }, h('div', { class: 'modal' }, title, pos,
    h('p', { class: 'hint', text: "People are let in one by one, in the order they arrived. Please don't close this page." }),
    h('div', { class: 'btns' }, h('button', { class: 'btn ghost', text: 'Leave', onclick: () => { box.remove(); go('#/home'); } }))));
  document.body.append(box);
  try {
    st = (await api('POST', '/queue/join')).data;
    while (st.state !== 'admitted') {
      if (token !== renderToken) return false;
      pos.textContent = st.position ? `#${st.position} in line` : '…';
      await sleep(1000);
      st = (await api('GET', '/queue/status')).data;
      if (st.state === 'none') st = (await api('POST', '/queue/join')).data;
    }
  } finally { box.remove(); }
  return token === renderToken;
}

// ------------------------------------------------------------ seat selection
async function viewEvent(eventId, showId, token) {
  await loadCatalog();
  const ev = S.events.find(e => e.id === eventId);
  if (!ev) return go('#/home');
  const sh = ev.shows.find(x => x.id === showId) || ev.shows[0];
  if (!(await ensureAdmitted(token)) || token !== renderToken) return;

  const P = { sel: [], avail: { booked: [], held: [], mine: [] }, hold: null, zoom: 1, expiresAt: 0 };
  const maxSeats = S.cfg.max_seats;
  const info = id => S.seatInfo[id];

  // ---- DOM skeleton
  const map = h('div', { class: 'hall' });
  const bar = h('div', { class: 'bottombar' });
  const modalHost = h('div');
  const tabs = h('div', { class: 'showtimes' }, ev.shows.map(x => h('button', {
    class: x.id === sh.id ? 'on' : '', text: x.time, onclick: () => go(`#/event/${ev.id}/${x.id}`) })));
  const maparea = h('div', { class: 'maparea' }, map);
  const zoomBtn = (t, d) => h('button', { text: t, 'aria-label': d > 0 ? 'Zoom in' : 'Zoom out', onclick: () => {
    P.zoom = Math.min(1.5, Math.max(0.6, +(P.zoom + d).toFixed(2))); map.style.zoom = P.zoom; } });
  show(h('div', { class: 'seatpage' },
    h('div', { class: 'sp-head' },
      h('button', { class: 'back', 'aria-label': 'Back', text: '‹', onclick: () => go('#/home') }),
      h('div', { class: 'grow' }, h('h2', { text: `${ev.title} - ${ev.language}` }),
        h('div', { class: 'meta', text: `${ev.venue} | ${ev.date} | ${sh.time}` })),
      h('span', { class: 'hint', text: `${S.user.first_name} ${S.user.last_name}` }),
      h('button', { class: 'linkbtn', text: 'My bookings', onclick: () => go('#/bookings') })),
    tabs, maparea, h('div', { class: 'zoom' }, zoomBtn('+', 0.1), zoomBtn('−', -0.1)),
    h('div', { class: 'legend' },
      h('span', {}, h('i'), 'Available'), h('span', {}, h('i', { class: 'sold' }), 'Sold'),
      h('span', {}, h('i', { class: 'held' }), 'Being booked'), h('span', {}, h('i', { class: 'sel' }), 'Selected')),
    bar, modalHost));

  // ---- seat map
  function drawMap() {
    const booked = new Set(P.avail.booked), held = new Set(P.avail.held), mine = new Set(P.avail.mine), sel = new Set(P.sel);
    const frag = document.createDocumentFragment();
    for (const tier of S.hall.tiers) {
      const t = h('div', { class: 'tier' }, h('div', { class: 'tierhead', text: `${inr(tier.price)} ${tier.name}` }));
      for (const row of tier.rows) {
        const r = h('div', { class: 'seatrow' }, h('div', { class: 'rowlabel', text: row.row }));
        row.blocks.forEach((blk, i) => {
          if (i) r.append(h('div', { class: 'aisle' }));
          r.append(h('div', { class: 'block' }, blk.map(s => {
            const st = sel.has(s.id) || mine.has(s.id) ? 'selected' : booked.has(s.id) ? 'sold' : held.has(s.id) ? 'held' : '';
            return h('button', { class: `seat ${st}${s.accessible ? ' acc' : ''}`, 'data-id': s.id,
              title: `${s.id} · ${inr(tier.price)}${st === 'sold' ? ' · sold' : st === 'held' ? ' · being booked' : ''}`,
              'aria-label': `Seat ${s.id} ${st || 'available'}`, disabled: st === 'sold' || st === 'held' || !!P.hold,
              onclick: () => toggle(s.id), text: s.accessible ? '♿' : s.n });
          })));
        });
        t.append(r);
      }
      frag.append(t);
    }
    frag.append(h('div', { class: 'screen' }), h('div', { class: 'screentext', text: 'All eyes this way please' }));
    map.replaceChildren(frag);
  }

  // ---- selection: up to 10, same row, side by side, no aisle in between
  function toggle(id) {
    if (P.hold) return;
    const s = info(id);
    if (P.sel.includes(id)) {
      const ps = P.sel.map(x => info(x).pos), end = s.pos === Math.min(...ps) || s.pos === Math.max(...ps);
      P.sel = end ? P.sel.filter(x => x !== id) : [id];     // clicking the middle starts a fresh selection
    } else if (!P.sel.length) {
      P.sel = [id];
    } else {
      const ps = P.sel.map(x => info(x).pos), first = info(P.sel[0]);
      const adjacent = s.row === first.row && s.block === first.block && (s.pos === Math.min(...ps) - 1 || s.pos === Math.max(...ps) + 1);
      if (!adjacent) { P.sel = [id]; toast('Seats must be next to each other in one row - selection restarted.'); }
      else if (P.sel.length >= maxSeats) toast(`You can select up to ${maxSeats} seats at a time.`);
      else P.sel.push(id);
    }
    P.sel.sort((a, b) => info(a).pos - info(b).pos);
    drawMap(); drawBar();
  }
  const price = ids => ids.reduce((n, x) => n + info(x).price, 0);

  function drawBar() {
    if (P.hold) { bar.replaceChildren(h('span', { class: 'sum', text: 'Seats on hold - complete payment to confirm.' })); return; }
    if (!P.sel.length) { bar.replaceChildren(h('span', { class: 'hint', text: `Select up to ${maxSeats} seats, side by side in one row.` })); return; }
    bar.replaceChildren(
      h('span', { class: 'sum' }, h('b', { text: `${P.sel.length} seat${P.sel.length > 1 ? 's' : ''}` }), `: ${P.sel.join(', ')}  ·  `, h('b', { text: inr(price(P.sel)) })),
      h('button', { class: 'btn green', text: 'Book tickets', onclick: startHold }),
      h('button', { class: 'btn ghost', text: 'Clear', onclick: () => { P.sel = []; drawMap(); drawBar(); } }));
  }

  // ---- availability polling
  async function refresh() {
    const { status, data } = await api('GET', `/shows/${sh.id}/availability`);
    if (status === 200) {
      P.avail = data;
      P.sel = P.sel.filter(x => !data.booked.includes(x) && !data.held.includes(x));
      drawMap(); drawBar();
    } else if (status === 401) { S.user = false; go('#/login'); }
  }

  // ---- hold -> pay
  async function startHold() {
    let r = await api('POST', '/hold', { show_id: sh.id, seat_ids: P.sel });
    if (r.status === 403) {                      // admission lapsed: queue again, then retry
      if (!(await ensureAdmitted(renderToken))) return;
      r = await api('POST', '/hold', { show_id: sh.id, seat_ids: P.sel });
    }
    if (r.status === 200) { beginPayment(r.data); return; }
    toast(r.data.detail || 'could not hold those seats');
    if (r.status === 409 || r.status === 400) P.sel = [];
    await refresh();
  }
  function beginPayment(hold) {
    P.hold = hold; P.expiresAt = Date.now() + hold.expires_in * 1000; P.sel = [];
    P.avail.mine = hold.seat_ids; drawMap(); drawBar();
    const timer = h('span', { class: 'timer' });
    const payBtn = h('button', { class: 'btn green', text: `Pay ${inr(hold.total)}` });
    const msg = h('div', { class: 'err', role: 'alert' });
    const cancel = h('button', { class: 'btn ghost', text: 'Cancel' });
    modalHost.replaceChildren(h('div', { class: 'overlay' }, h('div', { class: 'modal' },
      h('h3', { text: 'Complete your payment' }),
      h('div', { class: 'hint', text: 'Demo only - no real payment is taken.' }),
      h('div', { class: 'ticket' }, h('div', { text: `${ev.title} · ${sh.time}` }), h('div', { text: ev.date }),
        h('div', {}, h('b', { text: `Seats: ${hold.seat_ids.join(', ')}` })), h('div', {}, 'Total: ', h('b', { text: inr(hold.total) }))),
      h('p', {}, 'Seats are yours for ', timer),
      msg, h('div', { class: 'btns' }, cancel, payBtn))));
    const end = (text) => { clearInterval(tick); P.hold = null; modalHost.replaceChildren(); if (text) toast(text); refresh(); };
    const onTick = () => {
      const left = Math.max(0, Math.ceil((P.expiresAt - Date.now()) / 1000));
      timer.textContent = mmss(left); timer.classList.toggle('low', left <= 20);
      if (left <= 0) end('Time is up - your seats were released.');
    };
    const tick = setInterval(onTick, 250); onTick();
    prevTick = tick;
    cancel.onclick = async () => { await api('POST', '/release', { show_id: sh.id, seat_ids: hold.seat_ids }); end('Seats released.'); };
    payBtn.onclick = async () => {
      payBtn.disabled = cancel.disabled = true; msg.textContent = '';
      const r = await api('POST', '/confirm', { show_id: sh.id, seat_ids: hold.seat_ids });
      if (r.status === 200) { clearInterval(tick); P.hold = null; showTicket(r.data); return; }
      payBtn.disabled = cancel.disabled = false;
      if (r.status === 410 || r.status === 409) end(r.data.detail); else msg.textContent = r.data.detail || 'payment failed';
    };
  }
  let prevTick = null;
  function showTicket(o) {
    modalHost.replaceChildren(h('div', { class: 'overlay' }, h('div', { class: 'modal' },
      h('h3', { text: '🎉 Booking confirmed' }),
      h('div', { class: 'ticket' }, h('div', {}, h('b', { text: ev.title })), h('div', { text: `${ev.date} · ${sh.time}` }),
        h('div', { text: ev.venue }), h('div', {}, h('b', { text: `Seats: ${o.seat_ids.join(', ')}` })),
        h('div', { text: `Total paid: ${inr(o.total)}` }), h('div', { class: 'hint', text: `Booking ID ${o.order_id}` })),
      h('div', { class: 'btns' }, h('button', { class: 'btn ghost', text: 'My bookings', onclick: () => go('#/bookings') }),
        h('button', { class: 'btn', text: 'Back to events', onclick: () => go('#/home') })))));
    refresh();
  }

  // ---- go: first paint, resume an unfinished hold, keep polling
  drawMap(); drawBar();
  await refresh();
  const cur = (await api('GET', '/hold/current')).data.hold;
  if (cur) {
    if (cur.show_id === sh.id) beginPayment(cur);
    else { const other = S.events.find(e => e.shows.some(x => x.id === cur.show_id));
           if (other) { toast('You have seats on hold for another show - finish that first.'); return go(`#/event/${other.id}/${cur.show_id}`); } }
  }
  const poll = setInterval(() => { if (!P.hold) refresh(); }, 3000);
  cleanup = () => { clearInterval(poll); if (prevTick) clearInterval(prevTick); };
}

route();
