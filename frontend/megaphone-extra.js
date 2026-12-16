'use strict';
(() => {
  const el = id => document.getElementById(id);
  if (!el('megaphoneFilesRefresh')) return;
  let admin = false, online = false;
  const message = el('megaphoneMessage');
  const output = text => { message.textContent = text; };
  const request = async (path, body) => {
    const response = await fetch('/api/megaphone/' + path, {
      method:'POST', headers:{'Content-Type':'application/json','X-Request-ID':crypto.randomUUID()},
      body:JSON.stringify(body), signal:AbortSignal.timeout(7000)
    });
    const value = await response.json();
    if (!response.ok || !value.accepted) throw new Error(value.error || '指令未确认');
    return value;
  };
  async function run(path, data) {
    if (!admin) return;
    try { await request(path, data); output('指令已发送，请现场确认设备动作。'); }
    catch (error) { output(error.message); }
  }
  async function refreshFiles() {
    try {
      const response = await fetch('/api/megaphone/files', {signal:AbortSignal.timeout(6000)});
      const value = await response.json();
      if (!response.ok || !Array.isArray(value.files)) throw new Error(value.error || '读取设备文件失败');
      const select=el('megaphoneFile'), keep=select.value;
      select.replaceChildren(new Option('请选择设备上的文件',''), ...value.files.map(name=>new Option(name,name)));
      if (value.files.includes(keep)) select.value=keep;
      output(`设备上有 ${value.files.length} 个音频文件。`);
    } catch (error) { output(error.message); }
  }
  el('megaphoneFilesRefresh').onclick=refreshFiles;
  const selected=()=>{
    const name=el('megaphoneFile').value;
    if (!name) {output('请先选择设备中的音频文件。');return null;}
    return name;
  };
  el('megaphoneFilePlay').onclick=()=>{const name=selected();if(name) run('files/play',{name,loop:false});};
  el('megaphoneFileLoop').onclick=()=>{const name=selected();if(name) run('files/play',{name,loop:true});};
  el('megaphoneFileStop').onclick=()=>run('files/stop',{});
  for(const button of document.querySelectorAll('[data-mega-action]')) {
    button.onclick=()=>{
      const kind=button.dataset.kind, raw=kind ? button.dataset.value : button.dataset.on;
      const value=raw==='true'?true:raw==='false'?false:Number(raw);
      run(button.dataset.megaAction,kind?{kind,value}:{on:raw==='true'});
    };
  }
  el('megaphoneBrightness').oninput=()=>el('megaphoneBrightnessValue').textContent=el('megaphoneBrightness').value;
  el('megaphoneSetBrightness').onclick=()=>run('light',{kind:'brightness',value:Number(el('megaphoneBrightness').value)});
  (window.inspectionSessionReady || Promise.resolve(window.inspectionAccess)).then(account=>{
    admin=(!account.public_mode && !account.local_auth) || account.admin_full;
    const controls=document.querySelectorAll('#page-megaphone .megaphone-extra button, #page-megaphone .megaphone-extra input, #page-megaphone .megaphone-extra select');
    for(const control of controls) if(!control.hasAttribute('data-mega-pitch-control'))control.disabled=!admin;
    if(admin) refreshFiles();
  });
})();
