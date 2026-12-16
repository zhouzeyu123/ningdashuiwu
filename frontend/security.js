'use strict';
// Loaded before app.js so requests and realtime connections share session handling.
window.inspectionAccess = {public_mode: document.body.classList.contains('public-auth'), local_auth: document.body.classList.contains('local-auth'), admin_full: document.body.classList.contains('admin-full'), read_only: document.body.classList.contains('public-view')};
if (window.inspectionAccess.public_mode || window.inspectionAccess.local_auth || window.inspectionAccess.read_only) {
  if (window.inspectionAccess.local_auth && !window.inspectionAccess.admin_full) {
    const liveRobot = document.getElementById('robotToggle');
    if (liveRobot) { liveRobot.disabled = true; liveRobot.title = '本机登录调试不连接机器人'; }
  }
  const nativeFetch = window.fetch.bind(window);
  const controlClient = crypto.randomUUID();
  let controlSequence = 0;
  let csrf = '';
  window.fetch = async (input, init = {}) => {
    const url = new URL(typeof input === 'string' ? input : input.url, location.href);
    const headers = new Headers(init.headers || (input instanceof Request ? input.headers : undefined));
    const method = (init.method || (input instanceof Request ? input.method : 'GET')).toUpperCase();
    if (url.origin === location.origin && !['GET', 'HEAD'].includes(method)) await window.inspectionSessionReady;
    if (url.origin === location.origin && !['GET', 'HEAD'].includes(method)) headers.set('X-CSRF-Token', csrf);
    if (url.origin === location.origin && method === 'POST' && ['/api/robot/teleop','/api/robot/initialpose','/api/nav/point','/api/nav/cancel','/api/camera/ptz'].includes(url.pathname)) {
      if (!headers.has('X-Request-ID')) headers.set('X-Request-ID', crypto.randomUUID());
      headers.set('X-Control-Client', controlClient);
      headers.set('X-Control-Sequence', String(++controlSequence));
    }
    const response = await nativeFetch(input, {...init, headers});
    if (url.origin === location.origin && response.status === 401) location.replace('/login');
    return response;
  };
  const NativeSocket = window.WebSocket;
  window.WebSocket = class extends NativeSocket {
    constructor(...args) {
      super(...args);
      this.addEventListener('close', event => {
        if (event.code === 4401) location.replace('/login');
      });
    }
  };
  window.inspectionSessionReady = (async () => {
    const response = await fetch('/api/auth/me');
    if (!response.ok) throw new Error('登录已失效');
    const account = await response.json();
    csrf = account.csrf;
    window.inspectionAccess = account;
    const header = document.querySelector('header');
    const bar = document.createElement('span');
    bar.className = 'account-bar';
    const label = document.createElement('span');
    label.textContent = `${account.username} · ${account.local_auth ? '本机调试' : account.read_only ? '公网查看' : '公网操作'}`;
    bar.append(label);
    if (account.role === 'admin') {
      const admin = document.createElement('a');
      admin.href = '/admin'; admin.textContent = '账号管理'; bar.append(admin);
    }
    const logout = document.createElement('button');
    logout.type = 'button'; logout.textContent = '退出';
    logout.onclick = async () => {
      await fetch('/api/auth/logout', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
      location.replace('/login');
    };
    bar.append(logout); header?.append(bar);
    return account;
  })();
  window.inspectionSessionReady.catch(() => location.replace('/login'));
  document.addEventListener('DOMContentLoaded', async () => {
    try {
      await window.inspectionSessionReady;
      const response = await fetch('/api/reports');
      if (!response.ok) return;
      const {reports} = await response.json();
      const actions = document.querySelector('.report-actions');
      if (!actions || !reports.length) return;
      const select = document.createElement('select');
      select.setAttribute('aria-label', '选择巡检报告');
      reports.forEach(report => {
        const option = document.createElement('option'); option.value = report.id;
        option.textContent = `${new Date(report.created * 1000).toLocaleString()} · ${report.device}`;
        select.append(option);
      });
      const link = document.getElementById('reportDownloadBtn');
      const update = () => {
        link.href = `/api/reports/${encodeURIComponent(select.value)}/pdf`;
        link.classList.remove('disabled'); link.setAttribute('aria-disabled', 'false');
        link.textContent = '下载所选报告';
      };
      select.onchange = update; actions.prepend(select); update();
    } catch (_) { /* Session handling above supplies the login redirect. */ }
  });
} else {
  window.inspectionSessionReady = Promise.resolve(window.inspectionAccess);
}
