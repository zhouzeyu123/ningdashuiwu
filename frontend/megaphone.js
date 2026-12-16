'use strict';
(() => {
  const el = id => document.getElementById(id);
  if (!el('megaphonePanel')) return;
  let account = {}, status = {}, busy = false, pollTimer = null, stopped = false, volumeEdited = false, statusRequest = 0;
  const editable = ['megaphoneVolume','megaphoneSetVolume','megaphoneText','megaphoneVoice','megaphoneLoop','megaphoneSpeak'];
  function render() {
    const canControl = (!account.public_mode && !account.local_auth) || account.admin_full;
    for (const id of editable) el(id).disabled = !canControl || !status.online || busy;
    // Stop remains available while a new command is pending or reports are stale.
    el('megaphoneStop').disabled = !canControl || !status.driver_ready || !status.connected;
    el('megaphoneStatus').textContent = status.message || '状态未知';
    const address = el('megaphoneAddress');
    if (address && status.device) address.textContent = `${status.device.ip}:${status.device.port}`;
    if (status.device && el('megaphoneConfigIp') && document.activeElement !== el('megaphoneConfigIp')) el('megaphoneConfigIp').value=status.device.ip;
    if (status.device && el('megaphoneConfigPort') && document.activeElement !== el('megaphoneConfigPort')) el('megaphoneConfigPort').value=status.device.port;
    if (el('megaphoneLightState') && status.lights) {
      const light=status.lights;
      el('megaphoneLightState').textContent=`已下发：照明 ${light.on===null?'未设置':light.on?'开':'关'}，亮度 ${light.brightness ?? '--'}%，爆闪 ${light.flash===null?'未设置':light.flash?'开':'关'}，红蓝 ${light.redblue ?? '--'}。`;
    }
    if (el('megaphoneLightTiltState'))
      el('megaphoneLightTiltState').textContent=status.light_tilt_commanded == null
        ? '照明灯尚无角度下发记录。'
        : `照明灯上次下发 ${status.light_tilt_commanded}°，请观察实际位置。`;
    if (el('megaphonePitchState')) {
      const available=canControl && status.online && !status.pitch_moving;
      el('megaphonePitchHome').disabled=!available;
      el('megaphonePitchTarget').disabled=!available || !status.pitch_ready;
      el('megaphonePitchMove').disabled=!available || !status.pitch_ready;
      let text='先回默认角度，再设置目标。';
      if(status.pitch_moving)text=status.pitch_target===0?'正在回默认角度。':`正在分步转向 ${status.pitch_target}°。`;
      else if(status.pitch_ready)text=`上次下发 ${status.pitch_angle_commanded}°，可设置目标角度。`;
      el('megaphonePitchState').textContent=text;
    }
    el('megaphoneActualVolume').textContent = !status.stale && status.state?.volume_real != null ? status.state.volume_real : '--';
    el('megaphoneTemperature').textContent = !status.stale && status.state?.temperature_c != null ? status.state.temperature_c.toFixed(1) : '--';
    if (!volumeEdited && !status.stale && status.state?.volume_real != null) {
      el('megaphoneVolume').value = status.state.volume_real;
      el('megaphoneVolumeValue').textContent = status.state.volume_real;
    }
    if (!canControl) el('megaphoneMessage').textContent = '当前账号可查看设备状态，控制需要管理员权限。';
  }
  async function refresh() {
    clearTimeout(pollTimer);
    const id=++statusRequest;
    let nextStatus;
    try {
      const response = await fetch('/api/megaphone/status');
      if (!response.ok) throw new Error('设备状态读取失败');
      nextStatus = await response.json();
    } catch (error) {
      nextStatus = {online:false, stale:true, driver_ready:false, message:error.message};
    }
    if(id!==statusRequest)return;
    status=nextStatus;
    render();
    if (!stopped) pollTimer = setTimeout(refresh, document.hidden ? 10000 : status.pitch_moving ? 500 : 3000);
  }
  function requestId() {
    return crypto.randomUUID ? crypto.randomUUID() : 'request_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2);
  }
  async function command(action, payload) {
    if (busy && action !== 'tts/stop') return;
    busy = true; render();
    el('megaphoneMessage').textContent = '正在发送…';
    try {
      const response = await fetch('/api/megaphone/' + action, {
        method:'POST', headers:{'Content-Type':'application/json','X-Request-ID':requestId()},
        body:JSON.stringify(payload), signal:AbortSignal.timeout(7000),
      });
      const result = await response.json();
      if (!response.ok || !result.accepted) throw new Error(result.error || '指令未确认');
      el('megaphoneMessage').textContent = action === 'volume' ? '音量指令已发送，请核对实际音量回读。' : result.message;
    } catch (error) {
      el('megaphoneMessage').textContent = error.name === 'TimeoutError' ? '请求超时，执行结果未知；请先查看状态，再决定是否重发。' : error.message;
    } finally { busy = false; render(); }
  }
  el('megaphoneVolume').oninput = event => { volumeEdited = true; el('megaphoneVolumeValue').textContent = event.target.value; };
  el('megaphoneSetVolume').onclick = () => command('volume',{value:Number(el('megaphoneVolume').value)});
  el('megaphoneSpeak').onclick = () => {
    const text = el('megaphoneText').value.trim();
    if (!text) { el('megaphoneMessage').textContent = '请先输入播报文字。'; return; }
    command('tts',{text,voice:Number(el('megaphoneVoice').value),loop:el('megaphoneLoop').checked});
  };
  el('megaphoneStop').onclick = () => command('tts/stop',{});
  window.addEventListener('inspection:megaphone-pitch', refresh);
  window.addEventListener('pagehide', () => { stopped = true; clearTimeout(pollTimer); });
  window.addEventListener('pageshow', event => { if (event.persisted) { stopped = false; refresh(); } });
  (window.inspectionSessionReady || Promise.resolve(window.inspectionAccess)).then(value => { account=value; refresh(); });
})();
