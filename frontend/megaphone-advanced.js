'use strict';
(() => {
  const el=id=>document.getElementById(id);
  if(!el('megaphoneRedBlueMode'))return;
  let admin=false;
  const message=text=>{el('megaphoneMessage').textContent=text;};
  const log=(label,result)=>{
    const item=document.createElement('li');
    item.textContent=`${new Date().toLocaleTimeString()} ${label}：${result}`;
    const list=el('megaphoneActionLog');list.prepend(item);
    while(list.children.length>30)list.lastChild.remove();
  };
  async function run(path,data,label){
    if(!admin)return false;
    try{
      const response=await fetch('/api/megaphone/'+path,{method:'POST',
        headers:{'Content-Type':'application/json','X-Request-ID':crypto.randomUUID()},
        body:JSON.stringify(data),signal:AbortSignal.timeout(35000)});
      const value=await response.json();
      if(!response.ok||!value.accepted)throw new Error(value.error||'指令未确认');
      message(`${label}指令已发送，请现场确认设备动作。`);log(label,'已发送');return true;
    }catch(error){message(error.message);log(label,error.message);return false;}
  }
  const number=(id,min,max)=>{
    const raw=el(id).value.trim(),value=Number(raw);
    return raw&&Number.isInteger(value)&&value>=min&&value<=max?value:null;
  };
  const refreshFiles=()=>el('megaphoneFilesRefresh').click();
  el('megaphoneFileDelete').onclick=async()=>{
    const name=el('megaphoneFile').value;
    if(!name)return message('请先选择设备中的音频文件。');
    if(!confirm(`删除设备中的“${name}”？`))return;
    if(await run('files/delete',{name},'删除文件'))refreshFiles();
  };
  el('megaphoneUpload').onclick=async()=>{
    const file=el('megaphoneUploadFile').files[0];
    if(!file)return message('请先选择音频文件。');
    if(file.size<1||file.size>10*1024*1024||!/\.(mp3|wav|flac|aac|m4a)$/i.test(file.name))
      return message('仅支持 10 MB 内的 MP3、WAV、FLAC、AAC、M4A。');
    if(!admin)return;
    el('megaphoneUpload').disabled=true;message(`正在上传 ${file.name}…`);
    try{
      const response=await fetch('/api/megaphone/files/upload',{method:'POST',
        headers:{'Content-Type':'application/octet-stream','X-File-Name':encodeURIComponent(file.name),'X-Request-ID':crypto.randomUUID()},
        body:file,signal:AbortSignal.timeout(40000)});
      const value=await response.json();
      if(!response.ok||!value.accepted)throw new Error(value.error||'上传失败');
      message(`已上传 ${file.name}。`);log('上传文件','完成');refreshFiles();
    }catch(error){message(error.message);log('上传文件',error.message);}
    finally{el('megaphoneUpload').disabled=false;}
  };
  const modes=el('megaphoneRedBlueMode');
  for(let mode=1;mode<=16;mode++)modes.append(new Option(`模式 ${mode}`,String(mode)));
  el('megaphoneRedBlueOn').onclick=()=>{
    const value=Number(modes.value);
    if(value>5&&!confirm(`模式 ${value} 在部分固件上无法直接关闭，关闭时会短暂断开设备连接。继续？`))return;
    run('light',{kind:'redblue',value},`红蓝模式 ${value}`);
  };
  el('megaphoneRedBlueOff').onclick=()=>run('light',{kind:'redblue',value:0},'关闭红蓝');
  el('megaphoneAllOff').onclick=()=>run('light/alloff',{},'一键全关');
  el('megaphoneHardOff').onclick=()=>{
    if(confirm('逐级关灯诊断会连续下发多种关灯帧。继续？'))run('light/hardoff',{},'逐级关灯诊断');
  };
  el('megaphoneLightRecover').onclick=()=>{
    if(confirm('强制灭灯会断开喊话器连接约 2 秒。继续？'))run('light/recover',{},'强制灭灯');
  };
  el('megaphoneLightTiltMove').onclick=()=>{
    const angle=number('megaphoneLightTilt',-30,70);
    if(angle===null)return message('照明灯俯仰角度须在 −30～70°。');
    run('light/tilt',{angle},'照明灯俯仰');
  };
  async function runPitch(action,data,label){
    if(!admin)return;
    for(const control of document.querySelectorAll('[data-mega-pitch-control]'))control.disabled=true;
    await run('pitch/'+action,data,label);
    window.dispatchEvent(new Event('inspection:megaphone-pitch'));
  }
  el('megaphonePitchHome').onclick=()=>runPitch('home',{},'回默认角度');
  el('megaphonePitchMove').onclick=()=>{
    const target=number('megaphonePitchTarget',0,140);
    if(target===null)return message('请填写喊话器目标角度（0～140°）。');
    runPitch('target',{target},'转到目标角度');
  };
  el('megaphoneReconnect').onclick=()=>run('connection',{on:true},'重新连接');
  el('megaphoneDisconnect').onclick=()=>run('connection',{on:false},'断开连接');
  el('megaphoneSaveConfig').onclick=async()=>{
    const ip=el('megaphoneConfigIp').value.trim(),port=number('megaphoneConfigPort',1024,65535);
    if(!/^\d{1,3}(?:\.\d{1,3}){3}$/.test(ip)||port===null)return message('请输入有效的内网 IPv4 地址和端口。');
    if(!confirm(`将设备地址保存为 ${ip}:${port} 并重新连接？`))return;
    if(await run('config',{ip,port},'保存设备地址'))el('megaphoneAddress').textContent=`${ip}:${port}`;
  };
  for(const button of document.querySelectorAll('[data-mega-volume]'))button.onclick=()=>{
    el('megaphoneVolume').value=button.dataset.megaVolume;
    el('megaphoneVolumeValue').textContent=button.dataset.megaVolume;
    el('megaphoneSetVolume').click();
  };
  for(const button of document.querySelectorAll('[data-mega-brightness]'))button.onclick=()=>{
    el('megaphoneBrightness').value=button.dataset.megaBrightness;
    el('megaphoneBrightnessValue').textContent=button.dataset.megaBrightness;
    el('megaphoneSetBrightness').click();
  };
  el('megaphoneRawSend').onclick=()=>{
    const value=el('megaphoneRaw').value.trim(),hex=el('megaphoneRawHex').checked;
    if(!value)return message('请输入原始指令。');
    if(confirm(`向设备发送原始${hex?'字节':'文本'}指令？`))run('raw',{value,hex},'原始指令');
  };
  el('megaphoneClearLog').onclick=()=>el('megaphoneActionLog').replaceChildren();
  let eventCursor=0;
  const refreshEvents=async()=>{
    if(!admin||document.hidden)return;
    try{
      const response=await fetch(`/api/megaphone/events?since=${eventCursor}`,{signal:AbortSignal.timeout(3000)});
      if(!response.ok)return;
      const value=await response.json();
      if(value.latest_id<eventCursor){eventCursor=0;return;}
      for(const event of value.events||[]){log('驱动',event.message);eventCursor=event.id;}
    }catch{}
  };
  setInterval(refreshEvents,3000);
  let lastStatus='';
  new MutationObserver(()=>{
    const status=el('megaphoneStatus').textContent.trim();
    if(status&&status!==lastStatus){lastStatus=status;log('设备状态',status);}
  }).observe(el('megaphoneStatus'),{childList:true,characterData:true,subtree:true});
  (window.inspectionSessionReady||Promise.resolve(window.inspectionAccess)).then(account=>{
    admin=(!account.public_mode&&!account.local_auth)||account.admin_full;
    for(const button of document.querySelectorAll('[data-mega-volume]'))button.disabled=!admin;
    if(admin)fetch('/api/megaphone/status').then(response=>response.json()).then(status=>{
      if(status.device){el('megaphoneConfigIp').value=status.device.ip;el('megaphoneConfigPort').value=status.device.port;}
    }).catch(()=>{});
    if(admin)refreshEvents();
  });
})();
