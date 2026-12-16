'use strict';
(() => {
  const el = name => document.getElementById('gas' + name);
  const page = document.getElementById('page-gas');
  if (!page) return;
  const api = '/api/gas-monitor';
  const states = {disabled:'采集未启用', connecting:'正在读取检测仪', online:'六通道在线',
    partial:'部分通道异常', offline:'检测仪未响应', driver_missing:'缺少 Modbus 依赖',
    config_error:'本机配置有误', stale:'数据过期', demo:'演示模式'};
  const qualities = {stale:'数据过期', unavailable:'未收到读数', offline:'仪器标记离线',
    fault:'仪器标记故障', unknown:'未知报警码'};
  const historyForm=el('History'), configForm=el('Config');
  const cards=[], trend=Array.from({length:6},()=>[]);
  let activePage='overview', timer, pendingPoll=false, source, address, rows=[], loadedConfig=false, historyData=[], lastAlarms=0;

  function node(tag,text,parent){
    const result=document.createElement(tag);
    if(text!==undefined)result.textContent=text;
    if(parent)parent.append(result);
    return result;
  }
  function setText(target,text){if(target.textContent!==text)target.textContent=text;}
  function clock(value){return value ? new Date(value).toLocaleString() : '—';}
  function valueText(value,digits){return Number.isFinite(value) ? value.toFixed(Math.min(3,digits ?? 2)) : '—';}
  async function json(path, data){
    const response=await fetch(api+path,data===undefined?{signal:AbortSignal.timeout(6000)}:{
      method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data),signal:AbortSignal.timeout(8000)
    });
    const result=await response.json();
    if(!response.ok)throw new Error(result.error || (Array.isArray(result.detail)?result.detail[0]?.msg:result.detail) || '请求失败');
    return result;
  }
  for(let channel=1;channel<=6;channel++){
    const card=node('article',undefined,el('Channels'));card.className='gas-card';
    const label=node('h3','通道 '+channel,card), reading=node('strong','—',card), status=node('p','等待数据',card), limits=node('small','',card), last=node('p','',card);
    reading.className='gas-value';status.className='gas-status';limits.className=last.className='gas-muted';
    cards.push({card,label,reading,status,limits,last});
    for(const select of [el('TrendChannel'),el('HistoryChannel')])select.add(new Option('通道 '+channel,channel));
  }
  function paintTrend(canvas, series) {
    if(canvas.hidden||page.hidden)return;
    const w=canvas.clientWidth,h=canvas.clientHeight;
    if(!w||!h)return;
    const dpr=window.devicePixelRatio||1;
    if(canvas.width!==Math.round(w*dpr)||canvas.height!==Math.round(h*dpr)){canvas.width=Math.round(w*dpr);canvas.height=Math.round(h*dpr);}
    const c=canvas.getContext('2d');c.setTransform(dpr,0,0,dpr,0,0);c.clearRect(0,0,w,h);
    const valid=series.filter(row=>Number.isFinite(row.value));
    c.font='12px sans-serif';c.fillStyle='#aabac8';
    if(!valid.length){c.fillText('暂无该通道浓度数据',10,24);return;}
    const last=valid[valid.length-1], base=valid.filter(row=>row.unit===last.unit&&row.gas===last.gas);
    const minimum=Math.min(...base.map(row=>row.value)),maximum=Math.max(...base.map(row=>row.value));
    const margin=Math.max((maximum-minimum)*0.1,Math.abs(maximum)*0.01,0.001);
    const top=maximum+margin,bottom=minimum-margin,x0=67,h0=h-35;
    const start=series[0].ts,end=series[series.length-1].ts;
    const x=ts=>x0+(w-x0-12)*(ts-start)/Math.max(end-start,1);
    const y=value=>10+h0*(top-value)/(top-bottom);
    for(let i=0;i<=3;i++){
      const line=10+h0*i/3;
      c.strokeStyle='#284252';c.beginPath();c.moveTo(x0,line);c.lineTo(w-10,line);c.stroke();
      c.fillText(Number((top-(top-bottom)*i/3).toPrecision(4)),4,line+4);
    }
    c.fillText(last.unit+' · '+last.gas,x0,h-5);
    c.strokeStyle='#76e9d4';c.fillStyle='#76e9d4';c.lineWidth=2;
    c.beginPath();let contiguous=false,previous;
    for(const row of series){
      if(!Number.isFinite(row.value)||row.unit!==last.unit||row.gas!==last.gas){contiguous=false;continue;}
      const xx=x(row.ts),yy=y(row.value);
      if(contiguous&&row.ts-previous<=12000)c.lineTo(xx,yy);else c.moveTo(xx,yy);
      contiguous=true;previous=row.ts;
    }
    c.stroke();
    if(base.length===1){c.beginPath(); c.arc(x(last.ts),y(last.value),3,0,Math.PI*2);c.fill();}
  }
  function liveChart(){paintTrend(el('LiveChart'),trend[Number(el('TrendChannel').value)-1]||[]);}
  el('TrendChannel').onchange=liveChart;
  new ResizeObserver(liveChart).observe(el('LiveChart'));

  function display(data){
    if(source!==data.source||address!==data.address)trend.forEach(s=>s.length=0);
    source=data.source;address=data.address;rows=data.channels;
    const state=states[data.state] || '状态未知';
    const unconfirmed=new Map((data.unconfirmed_alarms || []).map(event=>[event.channel,event]));
    lastAlarms=data.alarm_count+unconfirmed.size;
    const alarms=rows.filter(row=>row.quality==='valid'&&[1,2,3].includes(row.alarm_code));
    const note=alarms.map(r=>(r.name || '通道 '+r.channel)+' '+r.alarm).join('、');
    const headline=[state,note,unconfirmed.size?unconfirmed.size+' 路报警尚未确认解除':''].filter(Boolean).join(' · ');
    const home=document.getElementById('homeGas');
    setText(home,headline);
    home.closest('button').dataset.gasAlarm=String(lastAlarms>0);
    setText(document.getElementById('homeGasTime'),data.valid_count ? '采集 '+clock(data.updated_at) : '等待有效读数');
    setText(el('Status'),headline+(data.archive_error?' · 历史存档暂不可用':''));
    el('Status').dataset.error=String(lastAlarms>0||!['online','demo','disabled'].includes(data.state));
    setText(el('Time'),data.updated_at?'最近轮询 '+clock(data.updated_at):'');
    el('Demo').hidden=data.source!=='demo';
    for(const [i,ui] of cards.entries()){
      const row=rows[i]||{channel:i+1,quality:'unavailable'};
      const valid=row.quality==='valid',alarm=valid&&[1,2,3].includes(row.alarm_code);
      const pending=unconfirmed.get(row.channel);
      ui.card.dataset.state=alarm||pending?'alarm':valid?'valid':'invalid';
      const name=data.source==='demo'?row.name:(row.name || pending?.name);
      const title='通道 '+row.channel+(name?' · '+name:'');
      setText(ui.label,title);
      el('TrendChannel').options[i].textContent=title;
      el('HistoryChannel').options[i+1].textContent=title;
      setText(ui.reading,valid?valueText(row.value,row.digits)+' '+row.unit:'—');
      const status=valid?row.alarm:(row.alarm || qualities[row.quality] || '未启用');
      setText(ui.status,pending?status+' · 上次'+(name===pending.name?'':pending.name+' ')+pending.alarm+'尚未确认解除':status);
      setText(ui.limits,row.low!=null&&row.high!=null?'低报 '+valueText(row.low,row.digits)+' / 高报 '+valueText(row.high,row.digits):'');
      setText(ui.last,valid?'采集 '+clock(row.sample_at):row.last_valid_at?'最后有效 '+valueText(row.last_value,row.digits)+' · '+clock(row.last_valid_at):'');
      if(activePage==='gas'){
        const ts=Date.parse(row.sample_at || data.updated_at);
        const points=trend[i];
        if(Number.isFinite(ts) && (points[points.length-1]?.ts!==ts || !valid&&points[points.length-1]?.value!==null)){
          points.push({...row,ts,value:valid?row.value:null});if(points.length>90)points.shift();
        }
      }
    }
    liveChart();
  }

  async function poll(){
    clearTimeout(timer);
    if(pendingPoll||document.hidden||!['overview','gas'].includes(activePage))return;
    pendingPoll=true;
    try{display(await json('/status'));}
    catch{
      const alert=lastAlarms?' · 上次 '+lastAlarms+' 路报警尚未确认解除':'';
      setText(document.getElementById('homeGas'),'平台数据暂不可用'+alert);
      setText(document.getElementById('homeGasTime'),'等待连接恢复');
      el('Status').dataset.error='true';setText(el('Status'),'平台数据暂不可用'+alert);
      for(const [i,ui] of cards.entries()){
        ui.card.dataset.state='invalid';setText(ui.reading,'—');setText(ui.status,'连接中断');
        const row=rows[i];
        setText(ui.last,row?.last_valid_at?'最后有效 '+valueText(row.last_value,row.digits)+' · '+clock(row.last_valid_at):'');
      }
    }
    finally{pendingPoll=false;timer=setTimeout(poll,activePage==='gas'?1100:2300);}
  }

  function parameters(){
    const query=new URLSearchParams();
    if(el('HistoryChannel').value)query.set('channel',el('HistoryChannel').value);
    for(const [key,field] of [['start','Start'],['end','End']]){
      if(el(field).value)query.set(key,new Date(el(field).value).toISOString());
    }
    return query;
  }
  function showRecords(records,alarms){
    const wrapper=el('Table'), table=node('table');
    const header=node('tr',undefined,node('thead',undefined,table));
    for(const title of ['采集时间','通道','气体','浓度','报警',...(alarms?['结束时间']:[])])node('th',title,header);
    const body=node('tbody',undefined,table);
    for(const record of records){
      const row=node('tr',undefined,body);
      const columns=[clock(record.sample_at),record.channel,record.name || record.gas,valueText(record.value)+' '+record.unit,record.alarm];
      if(alarms)columns.push(record.end_at?clock(record.end_at):'未收到解除回报');
      for(const value of columns)node('td',value,row);
    }
    wrapper.replaceChildren(table);
    historyData=records.slice().reverse().map(row=>({...row,ts:Date.parse(row.sample_at)}));
    el('HistoryChart').hidden=alarms||!el('HistoryChannel').value||!historyData.length;
    paintTrend(el('HistoryChart'),historyData);
    setText(el('HistoryStatus'),records.length?'显示最近 '+records.length+' 条实机记录。':'没有符合条件的实机记录。');
  }
  new ResizeObserver(()=>paintTrend(el('HistoryChart'),historyData)).observe(el('HistoryChart'));
  historyForm.onsubmit=async event=>{
    event.preventDefault();const submit=historyForm.querySelector('[type=submit]');submit.disabled=true;
    setText(el('HistoryStatus'),'正在查询');
    try{
      const kind=el('HistoryKind').value;
      const data=await json('/'+kind+'?'+parameters());
      showRecords(data.records,kind==='alarms');
    }catch(error){setText(el('HistoryStatus'),error.message);}
    finally{submit.disabled=false;}
  };
  el('Export').onclick=async()=>{
    const button=el('Export');button.disabled=true;
    try{
      const params=parameters();params.set('kind',el('HistoryKind').value);
      const response=await fetch(api+'/export.csv?'+params,{signal:AbortSignal.timeout(45000)});
      if(!response.ok){const value=await response.json();throw new Error(value.detail || '导出失败');}
      const url=URL.createObjectURL(await response.blob()), link=node('a');
      link.href=url;link.download='气体'+(el('HistoryKind').value==='alarms'?'报警':'历史')+'.csv';link.click();
      setTimeout(()=>URL.revokeObjectURL(url),3000);
      setText(el('HistoryStatus'),'CSV 已导出');
    }catch(error){setText(el('HistoryStatus'),error.message);}
    finally{button.disabled=false;}
  };

  function modeFields(){
    const live=configForm.elements.mode.value==='live';
    for(const key of ['port','baud','address']) configForm.elements[key].disabled=!live;
    configForm.elements.port.required=live;
  }
  async function refreshConfig(fill){
    const button=el('Scan');button.disabled=true;
    try{
      const data=await json('/config');
      el('Ports').replaceChildren(...data.ports.map(port=>new Option(port.description,port.port)));
      if(fill){for(const key of ['mode','port','baud','address'])configForm.elements[key].value=data.config[key];modeFields();loadedConfig=true;}
      setText(el('SettingsStatus'),data.ports.length?'找到 '+data.ports.length+' 个串口，请选择检测仪对应的端口。':'暂未枚举到串口。');
    }catch(error){setText(el('SettingsStatus'),error.message);}
    finally{button.disabled=false;}
  }
  el('Settings').ontoggle=()=>{if(el('Settings').open&&!loadedConfig)refreshConfig(true);};
  configForm.elements.mode.onchange=modeFields;
  el('Scan').onclick=()=>refreshConfig(!loadedConfig);
  configForm.onsubmit=async event=>{
    event.preventDefault();
    const submit=configForm.querySelector('[type=submit]');submit.disabled=true;
    try{
      const form=configForm.elements;
      await json('/config',{mode:form.mode.value,port:form.port.value.trim(),baud:Number(form.baud.value),address:Number(form.address.value)});
      trend.forEach(points=>points.length=0);setText(el('SettingsStatus'),'设置已保存');poll();
    }catch(error){setText(el('SettingsStatus'),error.message);}
    finally{submit.disabled=false;}
  };
  window.addEventListener('inspection:pagechange',event=>{activePage=event.detail.to;poll();});
  document.addEventListener('visibilitychange',poll);
  window.inspectionSessionReady.then(account=>{
    el('Settings').hidden=Boolean((account.public_mode||account.local_auth)&&!account.admin_full);poll();
  }).catch(()=>{});
})();
