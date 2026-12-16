'use strict';
const message = document.getElementById('message');
const devicesFrom = value => value.replaceAll('，', ',').split(',').map(v => v.trim()).filter(Boolean);
async function api(path, method = 'GET', body) {
  await window.inspectionSessionReady;
  const response = await fetch(path, {method, headers: {'Content-Type': 'application/json'},
    ...(body === undefined ? {} : {body: JSON.stringify(body)})});
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || '操作未完成');
  return data;
}
function cell(row, text) {
  const td = document.createElement('td'); td.textContent = text; row.append(td); return td;
}
async function refresh() {
  const {users} = await api('/api/admin/users');
  const list = document.getElementById('users'); list.replaceChildren();
  users.forEach(user => {
    const row = document.createElement('tr'); cell(row, user.username);
    const role = document.createElement('select');
    [['viewer','查看人员'],['operator','操作人员'],['admin','管理员']].forEach(([value,label]) => {
      const option = document.createElement('option'); option.value = value; option.textContent = label; role.append(option);
    });
    role.value = user.role; cell(row, '').append(role);
    const devices = document.createElement('input'); devices.value = user.devices.join(',');
    devices.setAttribute('aria-label', `${user.username} 的设备权限`); cell(row, '').append(devices);
    const enabled = document.createElement('input'); enabled.type = 'checkbox'; enabled.checked = user.enabled;
    enabled.setAttribute('aria-label', `启用 ${user.username}`); cell(row, '').append(enabled);
    const save = document.createElement('button'); save.type = 'button'; save.textContent = '保存';
    save.onclick = async () => {
      save.disabled = true;
      try {
        await api(`/api/admin/users/${encodeURIComponent(user.username)}`, 'PATCH', {role: role.value, enabled: enabled.checked, devices: devicesFrom(devices.value)});
        message.textContent = '已保存，该账号原有登录已失效。'; await refresh();
      } catch (error) { message.textContent = error.message; }
      finally { save.disabled = false; }
    };
    cell(row, '').append(save); list.append(row);
  });
  const {events} = await api('/api/admin/audit');
  const audit = document.getElementById('audit'); audit.replaceChildren();
  events.forEach(event => {
    const row = document.createElement('tr');
    [new Date(event.time * 1000).toLocaleString(), event.actor, event.action, event.target, event.result].forEach(value => cell(row, value));
    audit.append(row);
  });
}
document.getElementById('createUser').addEventListener('submit', async event => {
  event.preventDefault(); const form = event.currentTarget; const button = form.querySelector('button'); button.disabled = true;
  const fields = new FormData(form);
  try {
    await api('/api/admin/users', 'POST', {username: fields.get('username').trim(), password: fields.get('password'), role: fields.get('role'), devices: devicesFrom(fields.get('devices'))});
    form.reset(); message.textContent = '账号已创建。'; await refresh();
  } catch (error) { message.textContent = error.message; }
  finally { form.elements.password.value = ''; button.disabled = false; }
});
refresh().catch(error => { message.textContent = error.message; });
