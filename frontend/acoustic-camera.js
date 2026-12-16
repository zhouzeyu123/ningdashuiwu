'use strict';
(() => {
  const panel = document.getElementById('page-acoustic');
  if (!panel) return;
  const el = name => document.getElementById('acoustic' + name);
  const api = '/api/acoustic-camera', media = el('Video'), preview = el('Fallback');
  const select = el('Operation'), inputs = new Map(), charts = new Map();
  const groups = {imaging:['成像设置','定位校准'], alarms:['报警'], recording:['数据录制','视频与录制','存储'],
    settings:['设备维护','网络','麦克风自检','固件升级','设备账号']};
  const titles = {waveform:'波形',spectrum:'频谱',spectrogram:'语谱图',prpd:'PRPD 相位图谱',kurtosis:'峰度',energy:'频带能量'};
  const streamLabels = {waveform:'波形',spectrum:'频谱',prpd:'PRPD',survey:'巡检',alarm:'报警事件'};
  const chartSource = {waveform:'waveform',spectrum:'spectrum',spectrogram:'spectrum',prpd:'prpd',kurtosis:'survey',energy:'survey'};
  const dischargeTypes = {None:'未识别',Corona:'电晕',Surface:'沿面',Suspension:'悬浮'};
  const homeCharts = new Map([
    ['prpd', document.getElementById('homeAcousticChart')],
    ['spectrum', document.getElementById('homeSpectrumChart')],
  ]);
  const homeChartKeys = [...homeCharts.keys()].map(key => 'home:' + key);
  const homeMissing = new Set();
  const homeVideoMount = document.getElementById('homeAcousticVideoMount');
  const detailVideoMount = el('VideoMount'), videoStage = el('VideoStage');
  let sessionReady = false, homeVideoActive = false;
  const series = {waveform:[],spectrum:[],prpd:[],kurtosis:[],energy:[]};
  const axes = new Map(), dirty = new Set();
  const heatmap = document.createElement('canvas');
  const heatColumns = 150, heatRows = 64;
  heatmap.width=heatColumns;heatmap.height=heatRows;
  const heatContext=heatmap.getContext('2d');
  const heatColumn=heatContext.createImageData(1,heatRows);
  const heatHistory=[];
  const frames = {}, metadata = {}, missing = new Set(), metrics = new Map(), recentAlarms = [];
  const fieldLabels = {duration:'时长（秒）',enable:'启用',enabled:'启用',down:'频带下限（Hz）',up:'频带上限（Hz）',
    count:'每页条数',page:'页码（从 0 开始）',alarmConfirmed:'处理状态',conditionType:'触发类型',strategyName:'策略名称',
    startTime:'开始时间',endTime:'结束时间',recordId:'记录编号',recordIds:'记录编号列表',
    recordVideo:'同时录制视频',saveVideo:'保存视频',saveImage:'保存图片',userPasswd:'新密码',conditions:'触发条件',
    createTime:'创建时间',strategyEnabled:'启用报警',ip:'IPv4 地址',mask:'子网掩码',gateway:'网关',dns:'DNS 列表'};
  const options = {'alarm-records:alarmConfirmed':{'-1':'全部','0':'未处理','1':'已处理'},
    'image-prpdConfig:mode':{'0':'50 Hz','1':'60 Hz'},'image-pickupMode:mode':{'0':'关闭','1':'中心','2':'自动最大声源','3':'手动'},
    'update-confirm:type':{'0':'取消','1':'确认升级'}};
  let connection = {}, catalog = {}, view = 'live', active = false, playing = true, generation = 0;
  let socket, peer, retry, previewRetry, fallbackTimer, previewSocket, previewUrl, homeSocket, audio, audioContext, gain, recorder;
  let recordingAudio, listening=false, nextAudioTime=0;
  let directTimeout, directRetry, directWatch;
  let pageName='overview', pipVideo, pipTimer;
  let drawHandle=0, lastDraw=-Infinity, latestHomeSpl, latestHomePrpd, homeSurveyAt=0;
  let spectrumHold=null, heatIndex=0;
  let resultAction, resultData, waveformMode = 'linear', color = 'thermal', band = 'full', busy = false;
  const selectedRecords = new Set();

  function make(tag, content, parent) {
    const node = document.createElement(tag);
    if (content !== undefined) node.textContent = content;
    if (parent) parent.append(node);
    return node;
  }
  function message(content, error = false) {
    const status = el('Status');
    if(status.textContent!==content)status.textContent=content;
    if(status.dataset.error!==String(error))status.dataset.error=String(error);
  }
  async function call(path, body, init) {
    const response = await fetch(api + path, init || (body === undefined ? {} : {
      method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)
    }));
    const result = await response.json();
    if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '请求失败（' + response.status + '）');
    return result;
  }
  async function run(name, data = {}, confirmed = false) {
    return (await call('/run/' + name, {data, confirmed})).data;
  }
  function append(list, value, capacity) {
    list.push(value);
    if (list.length > capacity) list.shift();
  }
  function save(filename, blob) {
    const url = URL.createObjectURL(blob), link = make('a');
    link.href = url; link.download = filename; link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  function wsUrl(query = '') {
    return (location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws/acoustic-camera' + query;
  }
  function drawMetric(key, title, value, unit = '') {
    if (!metrics.has(key)) {
      const box = make('div',undefined,el('Metrics'));
      box.className = 'acoustic-metric';
      make('span',title,box);
      metrics.set(key,make('strong','—',box));
    }
    const text = Number.isFinite(value) ? value.toFixed(1) + unit : value || '—';
    if(metrics.get(key).textContent!==text)metrics.get(key).textContent=text;
  }
  function homeLabel(spl, prpd) {
    const home = document.getElementById('homeAcoustic');
    const level=Number.isFinite(spl)?'最大声压 '+spl.toFixed(1)+' dB':'等待设备上报';
    const details=[level];
    if(homeMissing.has('survey')) details.push('巡检数据重连中');
    if(homeMissing.has('prpd')) details.push('PRPD 数据过期');
    else if(prpd)details.push('放电类型 '+(dischargeTypes[prpd]||prpd));
    const text=details.join(' · ');
    if (home && home.textContent!==text) home.textContent=text;
  }
  function survey(payload) {
    const result = payload.result || {}, f = payload.featureCharts || {};
    drawMetric('spl','最大声压',result.maxSpl,' dB');
    drawMetric('floor','底噪',result.noiseFloor,' dB');
    drawMetric('distance','测距',result.distance > 0 ? result.distance : null,' m');
    if (f.freqL && f.freqH) drawMetric('range','频带',f.freqL/1000 + '–' + f.freqH/1000 + ' kHz');
    for (let i=0; i<Math.min(payload.splitScreenCount || 0, 8); i++) {
      const entry = payload.screenDBSpl?.[i];
      drawMetric('screen'+i,'分屏 '+(i+1),typeof entry === 'number' ? entry : entry?.maxSpl,' dB');
    }
    append(series.kurtosis,{full:f.kurtosis?.full?.value,band:f.kurtosis?.band?.value},120);
    append(series.energy,f.bandEnergy || {},120);
    scheduleDraw('kurtosis','energy');
    homeLabel(result.maxSpl,payload.prpdData?.typeString || metadata.prpd?.typeString);
  }
  function paintHeatColumn(values) {
    const bytes=heatColumn.data;
    for(let bin=0;bin<heatRows;bin++){
      const s=Math.max(0,Math.min(1,(values[bin]+55)/135));
      const offset=(heatRows-1-bin)*4;
      if(color==='grey'){
        bytes[offset]=bytes[offset+1]=bytes[offset+2]=s*255;
      }else{
        bytes[offset]=Math.round(12+Math.max(0,2*s-1)*239);
        bytes[offset+1]=Math.round(12+s*213);
        bytes[offset+2]=Math.round(30+(1-Math.abs(2*s-1))*170);
      }
      bytes[offset+3]=255;
    }
    heatContext.putImageData(heatColumn,heatIndex,0);
    heatIndex=(heatIndex+1)%heatColumns;
  }
  function ingestedSpectrum(values) {
    if(!spectrumHold || spectrumHold.length!==values.length) spectrumHold=values.slice();
    else for(let i=0;i<values.length;i++){
      if(Number.isFinite(values[i])&&(!Number.isFinite(spectrumHold[i])||values[i]>spectrumHold[i]))spectrumHold[i]=values[i];
    }
    const bins=new Float32Array(heatRows);
    for(let i=0;i<heatRows;i++){
      const start=Math.floor(i*values.length/heatRows);
      const end=Math.max(start+1,Math.floor((i+1)*values.length/heatRows));
      let peak=-65;
      for(let j=start;j<end;j++)if(Number.isFinite(values[j]))peak=Math.max(peak,values[j]);
      bins[i]=peak;
    }
    append(heatHistory,bins,heatColumns);
    paintHeatColumn(bins);
    scheduleDraw('spectrum','spectrogram');
  }
  function scheduleDraw(...keys) {
    for(const key of keys)dirty.add(key);
    if(!drawHandle)drawHandle=requestAnimationFrame(paintPending);
  }
  function paintPending(now) {
    drawHandle=0;
    if(now-lastDraw<1000/35){
      drawHandle=requestAnimationFrame(paintPending);
      return;
    }
    lastDraw=now;
    for(const key of dirty){
      if(key.startsWith('home:')){
        const channel=key.slice(5);
        if(pageName==='overview')draw(channel,homeCharts.get(channel));
      }else if(active&&view==='live'&&playing){
        if(key==='spectrum'&&spectrumHold){
          series.spectrum=spectrumHold;spectrumHold=null;
        }
        const chart=charts.get(key);
        if(chart)draw(key,chart);
      }
    }
    dirty.clear();
  }
  function receive(event) {
    const packet=JSON.parse(event.data), {channel} = packet;
    if (packet.state) {
      if(packet.state==='connected')missing.delete(channel);
      else missing.add(channel);
      return;
    }
    frames[channel]=Date.now();missing.delete(channel);
    if(channel==='spectrum'&&packet.meta?.sampleRate!==metadata.spectrum?.sampleRate) {
      spectrumHold=null;heatHistory.length=0;heatIndex=0;
    }
    if (packet.meta) metadata[channel]=packet.meta;
    if (channel === 'survey') survey(packet.data);
    if (channel === 'waveform') {
      series.waveform = series.waveform.concat(packet.values).slice(-480);
      scheduleDraw('waveform');
    }
    if (channel === 'spectrum') ingestedSpectrum(packet.values);
    if (channel === 'prpd') {
      series.prpd=packet.values;
      drawMetric('prpd','放电识别',dischargeTypes[packet.meta?.typeString] || packet.meta?.typeString);
      scheduleDraw('prpd');
    }
    if (channel === 'alarm') {
      append(recentAlarms,packet.data,10);
      el('LiveAlarms').replaceChildren(...recentAlarms.slice().reverse().map(row=>make('p',
        [row.recordTime || row.alarmTime || row.time, alarmReason(row)].filter(Boolean).join(' · '))));
    }
  }
  function picker(parent,label,choices,update) {
    const field=make('select',undefined,parent);
    field.setAttribute('aria-label',label);
    for (const [key,name] of Object.entries(choices)) field.add(new Option(name,key));
    field.onchange=()=>update(field.value);
  }
  for (const [key,label] of Object.entries(titles)) {
    const box=make('article',undefined,el('Charts'));
    box.className='acoustic-chart';
    const head=make('header',undefined,box);
    make('strong',label,head);
    if(key==='spectrum')picker(head,'频率坐标',{linear:'线性',log:'对数'},value=>{waveformMode=value;scheduleDraw(key);});
    if(key==='spectrogram')picker(head,'语谱图配色',{thermal:'热力',grey:'灰度'},value=>{
      color=value;heatIndex=0;heatHistory.forEach(paintHeatColumn);scheduleDraw(key);
    });
    if(key==='kurtosis'||key==='energy')picker(head,'分析频带',{full:'全频带',band:'选定频带'},value=>{
      band=value;panel.querySelectorAll('[aria-label="分析频带"]').forEach(node=>node.value=value);
      scheduleDraw('kurtosis','energy');
    });
    const canvas=make('canvas',undefined,box);
    canvas.setAttribute('aria-label',label);charts.set(key,canvas);
    let controls=el('ChartControls');
    if(!controls){
      controls=make('details',undefined,el('Metrics').parentElement);
      controls.id='acousticChartControls';
      make('summary','选择显示的图表',controls);
    }
    const choice=make('label',undefined,controls), toggle=make('input',undefined,choice);
    toggle.type='checkbox';toggle.checked=true;make('span',label,choice);
    toggle.onchange=()=>{box.hidden=!toggle.checked;if(toggle.checked)scheduleDraw(key);};
  }
  const chartResize=new ResizeObserver(()=>scheduleDraw(...homeChartKeys,...charts.keys()));
  for(const chart of [...charts.values(),...homeCharts.values()])chartResize.observe(chart);

  function verticalRange(key, min, max) {
    const base={spectrum:[-60,90],energy:[-20,100],kurtosis:[0,8]};
    const range=axes.get(key)||base[key]||(key==='prpd'?[0,Math.max(.0001,max*1.15)]:[-.001,.001]);
    if(key==='waveform'){
      const peak=Math.max(Math.abs(min),Math.abs(max));
      if(peak>range[1]){range[1]=peak*1.15;range[0]=-range[1];}
    }else if(key==='spectrum'||key==='energy'){
      if(min<range[0])range[0]=Math.floor(min/10)*10;
      if(max>range[1])range[1]=Math.ceil(max/10)*10;
    }else{
      if(min<range[0])range[0]=min;
      if(max>range[1])range[1]=max*1.15;
    }
    axes.set(key,range);
    return range;
  }
  function draw(key, canvas) {
    const w=canvas.clientWidth,h=canvas.clientHeight;
    if (!w || !h) return;
    const ratio=devicePixelRatio||1, width=Math.round(w*ratio), height=Math.round(h*ratio);
    if (canvas.width!==width||canvas.height!==height) {canvas.width=width;canvas.height=height;}
    const ctx=canvas.getContext('2d');
    ctx.setTransform(ratio,0,0,ratio,0,0);
    ctx.clearRect(0,0,w,h);
    const values=key==='kurtosis'||key==='energy'?series[key].map(sample=>sample[band]):series[key];
    if (key==='spectrogram') {
      const count=heatHistory.length, pixel=w/heatColumns;
      if(!count){ctx.fillStyle='#9db2bf';ctx.fillText('等待数据',6,16);return;}
      ctx.imageSmoothingEnabled=false;
      const older=(heatIndex+heatColumns-count)%heatColumns;
      const first=Math.min(heatColumns-older,count);
      ctx.drawImage(heatmap,older,0,first,heatRows,(heatColumns-count)*pixel,0,first*pixel,h);
      if(count>first)ctx.drawImage(heatmap,0,0,count-first,heatRows,(heatColumns-count+first)*pixel,0,(count-first)*pixel,h);
      return;
    }
    if (!values.length) {ctx.fillStyle='#9db2bf';ctx.fillText('等待数据',6,16);return;}
    ctx.strokeStyle='#243b4a';
    for (let i=1;i<4;i++) {ctx.beginPath();ctx.moveTo(0,i*h/4);ctx.lineTo(w,i*h/4);ctx.stroke();}
    const finite=values.filter(Number.isFinite);
    if(!finite.length)return;
    const prpd=key==='prpd', phases=metadata.prpd?.pageLength||values.length;
    const [low,high]=verticalRange(key,Math.min(...finite),Math.max(...finite));
    const span=Math.max(.0001,high-low);
    ctx.strokeStyle=ctx.fillStyle='#60e1cc';
    ctx.beginPath();let started=false;
    values.forEach((value,i)=>{
      if(!Number.isFinite(value)){started=false;return;}
      const x=prpd?(i%phases)*w/Math.max(1,phases-1):key==='spectrum'&&waveformMode==='log'?
        Math.log1p(i)*w/Math.log(Math.max(2,values.length)):i*w/Math.max(1,values.length-1);
      const y=h-13-(value-low)*(h-20)/span;
      if(prpd)ctx.fillRect(x,y,1.7,1.7);
      else if(started)ctx.lineTo(x,y);
      else{ctx.moveTo(x,y);started=true;}
    });
    ctx.stroke();ctx.fillStyle='#9db2bf';ctx.font='10px sans-serif';
    const axisLabel=key==='spectrum'||key==='energy'?' · '+low+' 至 '+high+' dB':'';
    const label=(prpd?'0° – 360°':key==='spectrum'&&metadata.spectrum?.sampleRate?'0 – '+metadata.spectrum.sampleRate/2000+' kHz':'')+axisLabel;
    if(label)ctx.fillText(label,5,h-2);
  }

  function closePreview() {
    clearTimeout(previewRetry);
    const current=previewSocket;previewSocket=null;current?.close();
    if(previewUrl){URL.revokeObjectURL(previewUrl);previewUrl=null;}
    preview.removeAttribute('src');preview.hidden=true;
  }
  function startPreview(id) {
    if (id!==generation || previewSocket || !media.hidden) return;
    el('VideoState').textContent='正在连接备用视频';
    const current=previewSocket=new WebSocket(wsUrl('?preview=1'));
    current.onmessage=event=>{
      if(current!==previewSocket||!media.hidden)return;
      if(typeof event.data==='string'){
        const state=JSON.parse(event.data).state;
        preview.hidden=true;
        el('VideoState').textContent=state==='busy'?'视频预览等待空闲连接':'视频已断开，正在重连';
        return;
      }
      if(previewUrl)URL.revokeObjectURL(previewUrl);
      preview.src=previewUrl=URL.createObjectURL(new Blob([event.data],{type:'image/jpeg'}));
    };
    current.onclose=()=>{
      if(current!==previewSocket)return;
      previewSocket=null;
      preview.hidden=true;
      el('VideoState').textContent='视频已断开，正在重连';
      previewRetry=setTimeout(()=>startPreview(id),2000);
    };
  }
  function closeDirectVideo() {
    clearTimeout(fallbackTimer);
    clearTimeout(directTimeout);
    clearInterval(directWatch);
    const current=peer;
    peer=null;
    current?.close();
    media.srcObject=null;
    media.hidden=true;
  }
  async function startVideo(id) {
    if(id!==generation || peer)return;
    if(!window.RTCPeerConnection){startPreview(id);return;}
    if(!previewSocket)el('VideoState').textContent='正在连接 WebRTC 视频';
    const rtc=peer=new RTCPeerConnection({iceServers:[]}), stream=new MediaStream();
    const {receiver}=rtc.addTransceiver('video',{direction:'recvonly'});
    if('jitterBufferTarget' in receiver)receiver.jitterBufferTarget=0;
    rtc.ontrack=event=>{
      if(rtc!==peer)return;
      stream.addTrack(event.track);
      if(media.srcObject!==stream)media.srcObject=stream;
    };
    const recoverDirect=()=>{
      if(rtc!==peer)return;
      closeDirectVideo();
      startPreview(id);
      directRetry=setTimeout(()=>startVideo(id),10000);
    };
    rtc.onconnectionstatechange=()=>{
      if(['failed','closed','disconnected'].includes(rtc.connectionState))recoverDirect();
    };
    fallbackTimer=setTimeout(()=>{if(rtc===peer && media.hidden)startPreview(id);},1500);
    directTimeout=setTimeout(()=>{if(media.hidden)recoverDirect();},6500);
    let lastFrames=0, lastFrameAt=performance.now(), lastBufferSample;
    const updateBufferStatus=async()=>{
      try{
        const reports=await receiver.getStats();
        if(rtc!==peer || media.hidden)return;
        const sample=Array.from(reports.values()).find(row=>row.type==='inbound-rtp' && row.kind==='video');
        if(!sample || !Number.isFinite(sample.jitterBufferDelay) || !Number.isFinite(sample.jitterBufferEmittedCount))return;
        const count=sample.jitterBufferEmittedCount-(lastBufferSample?.jitterBufferEmittedCount ?? 0);
        const delay=sample.jitterBufferDelay-(lastBufferSample?.jitterBufferDelay ?? 0);
        lastBufferSample=sample;
        if(count>0 && delay>=0)el('VideoState').textContent=`WebRTC 直连 · 接收缓冲约 ${Math.round(delay/count*1000)} ms`;
      }catch{}
    };
    directWatch=setInterval(()=>{
      const frames=media.getVideoPlaybackQuality?.().totalVideoFrames;
      if(frames===undefined || media.hidden)return;
      if(frames!==lastFrames){
        lastFrames=frames;
        lastFrameAt=performance.now();
        updateBufferStatus();
      }else if(performance.now()-lastFrameAt>=4000){
        recoverDirect();
      }
    },1000);
    try {
      await rtc.setLocalDescription(await rtc.createOffer());
      if (rtc.iceGatheringState!=='complete') await new Promise(resolve=>{
        const finish=()=>{rtc.removeEventListener('icegatheringstatechange',check);resolve();};
        const check=()=>{if(rtc.iceGatheringState==='complete')finish();};
        rtc.addEventListener('icegatheringstatechange',check);setTimeout(finish,1000);
      });
      if(rtc!==peer)return;
      const answer=await call('/rtc',{sdp:rtc.localDescription.sdp});
      if(rtc===peer)await rtc.setRemoteDescription({type:'answer',sdp:answer.sdp});
    } catch {recoverDirect();}
  }
  function subscribe(id) {
    const current=socket=new WebSocket(wsUrl());
    current.onmessage=event=>{if(id===generation)receive(event);};
    current.onclose=()=>{
      if(id!==generation)return;
      for(const channel of Object.keys(streamLabels))missing.add(channel);
      retry=setTimeout(()=>subscribe(id),2000);
    };
  }
  function stopAudio() {
    const current=audio;audio=null;current?.close();
    audioContext?.close().catch(()=>{});audioContext=null;gain=null;recordingAudio=null;nextAudioTime=0;
    listening=false;el('Listen').textContent='现场收声';
  }
  function startAudio() {
    if(audioContext)return;
    const context=audioContext=new AudioContext();
    const playback=gain=context.createGain();
    playback.gain.value=0;
    playback.connect(context.destination);
    const recording=recordingAudio=context.createMediaStreamDestination();
    const current=audio=new WebSocket(wsUrl('?audio=1'));
    current.binaryType='arraybuffer';
    const failed=()=>{
      if(audioContext!==context)return;
      stopAudio();message('现场收声已断开',true);
    };
    current.onclose=failed;
    context.resume().catch(failed);
    current.onmessage=event=>{
      if(audio!==current)return;
      if(typeof event.data==='string'){
        if(listening)el('Listen').textContent='收声重连中（点击停止）';
        return;
      }
      const data=new DataView(event.data),length=(data.byteLength-4)/4;
      if(!Number.isInteger(length)||length<1)return;
      const rate=data.getUint32(0);
      if(rate<8000||rate>48000)return;
      const buffer=context.createBuffer(1,length,rate),samples=buffer.getChannelData(0);
      for(let i=0;i<length;i++)samples[i]=Math.max(-1,Math.min(1,data.getFloat32(4+4*i)));
      const source=context.createBufferSource();
      source.buffer=buffer;source.connect(playback);source.connect(recording);
      const now=context.currentTime;
      if(nextAudioTime<now||nextAudioTime>now+.35)nextAudioTime=now+.06;
      source.start(nextAudioTime);nextAudioTime+=buffer.duration;
      if(listening)el('Listen').textContent='停止收声';
    };
  }
  function stop() {
    generation++;
    clearTimeout(retry);clearTimeout(directRetry);
    socket?.close();socket=null;
    closeDirectVideo();
    closePreview();
    if(recorder?.state==='recording')recorder.stop();
    stopPip();
    stopAudio();
    el('VideoState').textContent='视频已暂停';
  }
  function start() {
    stop();
    if(!active||!playing||view!=='live'||document.hidden)return;
    missing.clear();
    for(const chart of charts.values())delete chart.parentElement.dataset.stale;
    for(const key of Object.keys(series))series[key]=[];
    heatHistory.length=0;heatIndex=0;spectrumHold=null;axes.clear();
    for(const key of Object.keys(frames))delete frames[key];
    scheduleDraw(...charts.keys());
    subscribe(generation);startVideo(generation);
  }
  media.onplaying=media.onloadeddata=media.onresize=()=>{
    if(!peer || !media.hidden || !media.videoWidth || media.readyState<2)return;
    clearTimeout(fallbackTimer);
    clearTimeout(directTimeout);
    media.hidden=false;
    closePreview();
    el('VideoState').textContent='WebRTC 直连';
  };
  preview.onload=()=>{
    if(previewSocket && media.hidden && preview.hidden){
      preview.hidden=false;
      el('VideoState').textContent='备用视频（JPEG）';
    }
  };
  preview.onerror=()=>{if(preview.hasAttribute('src')){preview.hidden=true;el('VideoState').textContent='视频通道未响应';}};
  el('Play').onclick=()=>{playing=!playing;el('Play').textContent=playing?'暂停':'继续播放';start();};
  el('Listen').onclick=()=>{
    if(listening){
      listening=false;
      if(recorder?.state==='recording'){
        if(gain)gain.gain.value=0;
        el('Listen').textContent='现场收声';
      }else stopAudio();
      return;
    }
    if(!playing){message('请先启动实时监测',true);return;}
    try {
      startAudio();
      listening=true;
      gain.gain.value=Number(el('Volume').value);
      el('Listen').textContent='停止收声';
    }catch(error){stopAudio();message(error.message,true);}
  };
  el('Volume').oninput=()=>{if(gain && listening)gain.gain.value=Number(el('Volume').value);};
  function capture(canvas=make('canvas')) {
    const source=!media.hidden&&media.videoWidth?media:!preview.hidden&&preview.naturalWidth?preview:null;
    if(!source)throw new Error('等待视频画面后再操作');
    if(!canvas.dataset.sized){canvas.width=source.videoWidth||source.naturalWidth;canvas.height=source.videoHeight||source.naturalHeight;canvas.dataset.sized='yes';}
    canvas.getContext('2d').drawImage(source,0,0,canvas.width,canvas.height);
    return canvas;
  }
  el('Screenshot').onclick=()=>{
    try{capture().toBlob(blob=>{if(blob)save('声纹相机-'+Date.now()+'.png',blob);},'image/png');}
    catch(error){message(error.message,true);}
  };
  el('Record').onclick=()=>{
    if(recorder?.state==='recording'){recorder.stop();return;}
    let stream;
    try{
      const canvas=capture();
      stream=canvas.captureStream(12);
      try{
        startAudio();
        for(const track of recordingAudio.stream.getAudioTracks())stream.addTrack(track.clone());
      }catch{
        if(!listening)stopAudio();
        message('相机收音不可用，将只录制画面。',true);
      }
      const current=recorder=new MediaRecorder(stream),chunks=[];
      current.ondataavailable=event=>{if(event.data.size)chunks.push(event.data);};
      current.start(1000);el('Record').textContent='停止并保存';
      const captureTimer=setInterval(()=>{try{capture(canvas);}catch{if(current.state==='recording')current.stop();}},83);
      current.onstop=()=>{
        clearInterval(captureTimer);
        stream.getTracks().forEach(track=>track.stop());
        if(recorder===current){
          recorder=null;
          el('Record').textContent='本机录像';
          if(!listening)stopAudio();
        }
        if(chunks.length)save('声纹相机-'+Date.now()+(current.mimeType.includes('mp4')?'.mp4':'.webm'),new Blob(chunks,{type:current.mimeType}));
      };
    }catch(error){
      stream?.getTracks().forEach(track=>track.stop());
      if(!listening)stopAudio();
      message(error.message,true);
    }
  };
  el('Full').onclick=()=>el('Media').requestFullscreen().catch(error=>message(error.message,true));
  function stopPip() {
    clearInterval(pipTimer);
    if(!pipVideo)return;
    pipVideo.srcObject?.getTracks().forEach(track=>track.stop());
    pipVideo.remove();pipVideo=null;
  }
  el('Pip').onclick=async()=>{
    try {
      if(document.pictureInPictureElement)await document.exitPictureInPicture();
      else if(!media.hidden&&media.requestPictureInPicture)await media.requestPictureInPicture();
      else {
        if(!document.pictureInPictureEnabled)throw new Error('此浏览器不支持画中画');
        const canvas=capture(), stream=canvas.captureStream(8);
        const player=pipVideo=make('video',undefined,el('Media'));
        player.hidden=true;player.muted=true;player.playsInline=true;player.srcObject=stream;
        player.addEventListener('leavepictureinpicture',stopPip,{once:true});
        pipTimer=setInterval(()=>{try{capture(canvas);}catch{stopPip();}},125);
        await player.play();
        await player.requestPictureInPicture();
      }
    }catch(error){stopPip();message(error.message,true);}
  };

  function show(destination) {
    view=destination;
    for(const button of panel.querySelectorAll('[data-ac-view]'))button.setAttribute('aria-pressed',String(button.dataset.acView===view));
    panel.querySelector('[data-ac-panel="live"]').hidden=view!=='live';
    el('Operations').hidden=view==='live';
    el('Connection').hidden=view!=='settings'||!connection.host;
    if(view==='live'){start();return;}
    stop();
    const previous=select.value;
    select.replaceChildren();
    for(const group of groups[view]) {
      const list=make('optgroup',undefined,select);list.label=group;
      if(group==='固件升级'&&connection.host)list.append(new Option('上传厂家固件','firmware'));
      if(group==='存储'&&connection.host)list.append(new Option('浏览设备文件','media'));
      for(const [key,item] of Object.entries(catalog))if(item.group===group)list.append(new Option(item.label,key));
      if(!list.children.length)list.remove();
    }
    if([...select.options].some(option=>option.value===previous))select.value=previous;
    el('OperationBody').hidden=!select.options.length;
    if(select.options.length)prepare();
    else message('此页面需要管理员权限');
  }
  for(const button of panel.querySelectorAll('[data-ac-view]')) button.onclick=()=>show(button.dataset.acView);
  function formField(field,action) {
    const label=make('label',fieldLabels[field.name]||field.name,el('Params'));
    const choices=options[action+':'+field.name];
    let input;
    if(choices||field.type==='boolean'){
      input=make('select',undefined,label);
      if(!field.required)input.add(new Option('默认 / 不修改',''));
      for(const [value,title] of Object.entries(choices||{false:'否',true:'是'}))input.add(new Option(title,value));
    }else{
      input=make(field.type==='json'?'textarea':'input',undefined,label);
      if(input.tagName==='INPUT')input.type=field.type==='number'?'number':field.name.toLowerCase().includes('pass')?'password':'text';
      if(input.type==='number')input.step='any';
      if(input.type!=='password')input.placeholder=field.example||'';
    }
    input.required=field.required;
    if(field.help)make('small',field.help.split(String.fromCharCode(96)).join(''),label);
    inputs.set(field.name,{field,input});
  }
  function prepare() {
    const name=select.value,spec=catalog[name];
    el('Firmware').hidden=name!=='firmware';
    el('ActionForm').hidden=!spec;
    el('OperationHelp').textContent=spec?.help||'';
    el('Params').replaceChildren();el('Result').replaceChildren();
    el('Export').hidden=true;el('ReadStrategy').hidden=el('ImportLabel').hidden=!spec?.editor;
    resultData=undefined;inputs.clear();selectedRecords.clear();
    if(name==='media'){browse('/media/');return;}
    if(!spec)return;
    if(spec.editor==='settings'){
      const label=make('label','整机配置 JSON',el('Params'));
      const input=make('textarea',undefined,label);input.required=true;
      inputs.set('_document',{field:{name:'整机配置',type:'json'},input});
    }
    el('ReadStrategy').textContent=spec.editor==='settings'?'载入当前配置':'载入当前策略';
    el('ImportLabel').firstChild.textContent=spec.editor==='settings'?'载入配置 JSON':'载入策略 JSON';
    for(const field of (spec.editor==='strategy'?catalog['alarm-strategy-save'].params:spec.params))formField(field,name);
    if(inputs.has('page'))inputs.get('page').input.value=0;
    if(inputs.has('count'))inputs.get('count').input.value=20;
    if(inputs.has('duration'))inputs.get('duration').input.value=5;
    el('Run').textContent=spec.method==='GET'||spec.readpost?'查询':spec.label;
    el('Run').classList.toggle('acoustic-danger',Boolean(spec.confirm));
  }
  select.onchange=prepare;
  function fill(data) {
    if(inputs.has('_document')){
      inputs.get('_document').input.value=JSON.stringify(data,null,2);return;
    }
    for(const [name,{field,input}] of inputs){
      if(data?.[name]!=null)input.value=field.type==='json'?JSON.stringify(data[name],null,2):String(data[name]);
    }
  }
  function choose(name,data,submit=true) {
    if(!catalog[name])return;
    select.value=name;prepare();fill(data);
    if(submit)el('ActionForm').requestSubmit();
  }
  function formData() {
    const values={};
    for(const [key,{field,input}] of inputs) {
      if(input.value==='')continue;
      if(field.type==='boolean')values[key]=input.value==='true';
      else if(field.type==='number')values[key]=Number(input.value);
      else if(field.type==='json'){
        try{values[key]=JSON.parse(input.value);}catch{throw new Error((fieldLabels[key]||key)+' 格式有误');}
      }else values[key]=input.value;
    }
    if(inputs.has('_document')){
      if(!values._document || Array.isArray(values._document)||typeof values._document!=='object')throw new Error('配置需要是 JSON 对象');
      return values._document;
    }
    return values;
  }
  async function browse(path) {
    const target=el('Result');
    if(select.value!=='media')return;
    target.replaceChildren(make('p','正在读取设备文件'));
    try {
      const data=await call('/media?path='+encodeURIComponent(path));
      if(select.value!=='media')return;
      const selected=new Set();
      target.replaceChildren();
      make('h3',data.path==='/media/'?'设备文件':'设备文件 '+data.path.slice(6),target);
      const toolbar=make('div',undefined,target);toolbar.className='acoustic-actions';
      make('button','刷新',toolbar).onclick=()=>browse(data.path);
      if(data.path!=='/media/')make('button','上一级',toolbar).onclick=()=>browse(data.path.replace(/[^/]+\/$/,''));
      const batch=make('button','批量下载',toolbar);batch.disabled=true;
      batch.onclick=async()=>{
        batch.disabled=true;
        try{
          message('正在从相机打包文件');
          const response=await fetch(api+'/media/batch',{method:'POST',headers:{'Content-Type':'application/json'},
            body:JSON.stringify({paths:[...selected]})});
          if(!response.ok){const body=await response.json();throw new Error(body.detail||'批量下载失败');}
          save('声纹相机文件.zip',await response.blob());message('文件已打包');
        }catch(error){message(error.message,true);}
        finally{batch.disabled=!selected.size;}
      };
      if(!data.files.length){make('p','这个目录没有可导出的文件',target);return;}
      const table=make('table',undefined,target),head=make('tr',undefined,make('thead',undefined,table));
      for(const column of ['选择','文件名','大小','日期','操作'])make('th',column,head);
      const body=make('tbody',undefined,table);
      for(const file of data.files){
        const row=make('tr',undefined,body), pick=make('td',undefined,row);
        if(!file.directory){
          const check=make('input',undefined,pick);check.type='checkbox';check.setAttribute('aria-label','选择 '+file.name);
          check.onchange=()=>{
            if(check.checked)selected.add(file.path);else selected.delete(file.path);
            batch.disabled=!selected.size;
          };
        }
        const name=make('td',undefined,row);
        if(file.directory)make('button',file.name+' /',name).onclick=()=>browse(file.path);
        else name.textContent=file.name;
        make('td',file.size,row);make('td',file.modified,row);
        const action=make('td',undefined,row);
        if(!file.directory){
          const link=make('a','下载',action);link.href=api+'/download?path='+encodeURIComponent(file.path);
          make('button','删除',action).onclick=async()=>{
            if(!window.confirm('删除相机上的「'+file.name+'」？'))return;
            try{await run('file-delete',{path:file.path},true);await browse(data.path);}
            catch(error){message(error.message,true);}
          };
        }
      }
    }catch(error){target.replaceChildren(make('p',error.message));message(error.message,true);}
  }
  function addFiles(data,target,seen=new Set()) {
    if(!data||typeof data!=='object')return;
    for(const [key,value] of Object.entries(data)){
      if(typeof value==='object')addFiles(value,target,seen);
      if(typeof value!=='string')continue;
      if(/(^|\/)(media|workdir)\//.test(value)&&/\.(jpg|jpeg|png|wav|mp4|cdat|zip|csv|json|log|txt)$/i.test(value)&&!seen.has(value)){
        seen.add(value);
        const link=make('a','下载 '+value.split('/').pop(),target);
        link.href=api+'/download?path='+encodeURIComponent(value);
        make('br',undefined,target);
      }
      if(/ImageData$/.test(key)&&value.length>40&&/^[A-Za-z0-9+/=\r\n]+$/.test(value)){
        const image=make('img',undefined,target);
        image.alt=key;image.style.maxWidth='min(100%, 640px)';image.src='data:image/jpeg;base64,'+value;
      }
    }
  }
  function alarmReason(row) {
    const labels={spl:'声压超限',prpd:'局部放电',gasLeak:'气体泄漏',kurtosis:'峰度',bandEnergy:'频带能量',soundLocation:'声源位置'};
    const direct=row.triggerReason||row.alarmTriggerReason||row.triggerDescription;
    if(direct)return direct;
    if(row.triggeredConditions?.length)return row.triggeredConditions.map(({type})=>{
      if(type==='gasLeak'&&Number.isFinite(row.gasLeakRate)&&Number.isFinite(row.gasLeakTriggerThreshold)){
        return '气体泄漏 '+row.gasLeakRate.toFixed(1)+' mL/s（门限 '+row.gasLeakTriggerThreshold+'）';
      }
      return labels[type]||type||'设备报警';
    }).join('、');
    return labels[row.conditionType]||row.conditionType||'—';
  }
  function records(data,target) {
    const rows=data.records||data.datas;
    if(!Array.isArray(rows))return false;
    const alarms=resultAction==='alarm-records';
    make('p','共 '+(data.total??rows.length)+' 条记录',target);
    const table=make('table',undefined,target),head=make('tr',undefined,make('thead',undefined,table)),body=make('tbody',undefined,table);
    ['选择','编号','时间','触发原因','处理状态','操作'].forEach(text=>make('th',text,head));
    for(const row of rows){
      const id=row.recordId??row.id,tr=make('tr',undefined,body),check=make('input',undefined,make('td',undefined,tr));
      check.type='checkbox';check.setAttribute('aria-label','选择记录 '+id);
      check.onchange=()=>{if(check.checked)selectedRecords.add(id);else selectedRecords.delete(id);};
      for(const value of [id,row.recordTime||row.alarmTime||row.time||row.createdTime,alarmReason(row),row.alarmConfirmed===undefined?'—':row.alarmConfirmed?'已处理':'未处理'])make('td',value??'—',tr);
      const details=make('button','查看',make('td',undefined,tr));
      details.onclick=()=>alarms?choose('alarm-record',{recordId:id}):choose('image-imrHistoryData',{id});
    }
    const tools=make('div',undefined,target);tools.className='acoustic-actions';
    if(inputs.has('page')){
      const page=inputs.get('page').input,index=Number(page.value),count=Number(inputs.get('count').input.value);
      const previous=make('button','上一页',tools),next=make('button','下一页',tools);
      previous.disabled=index<1;next.disabled=(index+1)*count>=(data.total??rows.length);
      previous.onclick=()=>{page.value=index-1;el('ActionForm').requestSubmit();};
      next.onclick=()=>{page.value=index+1;el('ActionForm').requestSubmit();};
    }
    const remove=alarms?'alarm-recordDelete':'image-imrHistoryDataDelete';
    if(catalog[remove])make('button','删除所选记录',tools).onclick=()=>{
      if(selectedRecords.size)choose(remove,{recordIds:[...selectedRecords]},false);else message('请先选择记录',true);
    };
    return true;
  }
  function display(data) {
    const target=el('Result');
    target.replaceChildren();
    if(!data||typeof data!=='object'){make('p',data||'相机已接受操作',target);return;}
    if(resultAction==='alarm-statistics'&&Array.isArray(data.statistics)){
      const categories={}, times={};
      const labels={spl:'声压超限',prpd:'局部放电',gasLeak:'气体泄漏',kurtosis:'峰度',bandEnergy:'频带能量',soundLocation:'声源位置'};
      for(const row of data.statistics){
        const when=row.minute||row.hour||row.day||row.month||'未知';
        const count=Number(row.count)||0, key=labels[row.conditionType]||row.conditionType||'其他';
        categories[key]=(categories[key]||0)+count;times[when]=(times[when]||0)+count;
      }
      make('h3','报警总数 '+Object.values(categories).reduce((a,b)=>a+b,0),target);
      for(const [title,values] of [['报警分布',categories],['报警趋势',times]]){
        make('h3',title,target);
        const max=Math.max(1,...Object.values(values));
        const box=make('div',undefined,target);box.className='acoustic-stats';
        for(const [label,count] of Object.entries(values).slice(-120)){
          const row=make('div',undefined,box);
          make('span',label,row);
          const bar=make('progress',undefined,row);bar.max=max;bar.value=count;
          make('strong',count,row);
        }
        if(!Object.keys(values).length)make('p','所选时间内没有报警',box);
      }
    }else if(!records(data,target)) {
      if(resultAction==='alarm-record'&&catalog['alarm-recordConfirm']){
        const row=data.record||data;
        make('button','处理此报警',target).onclick=()=>choose('alarm-recordConfirm',{recordId:row.recordId??row.id},false);
      }
      const safe=JSON.stringify(data,(key,value)=>/ImageData$/.test(key)&&typeof value==='string'?'（预览见下方）':value,2);
      make('pre',safe,target);
    }
    addFiles(data,target);
  }
  el('ActionForm').onsubmit=async event=>{
    event.preventDefault();
    const name=select.value,spec=catalog[name];
    if(busy||!spec)return;
    try{
      const body=formData();
      if(spec.confirm&&!window.confirm('确认执行「'+spec.label+'」？'))return;
      busy=true;el('Run').disabled=true;message('正在执行 '+spec.label);
      const result=await run(name,body,Boolean(spec.confirm));
      if(select.value!==name)return;
      resultAction=name;resultData=result;selectedRecords.clear();
      display(result);el('Export').hidden=result==null;
      if(['alarm-strategyExport','device-settingsExport'].includes(name)&&result)el('Export').click();
      message(spec.method==='GET'||spec.readpost?'查询完成':'相机已接受操作');
    }catch(error){message(error.message,true);}
    finally{busy=false;el('Run').disabled=false;}
  };
  el('Export').onclick=()=>{
    if(resultData===undefined)return;
    if(resultAction==='alarm-records'){
      const rows=(resultData.records||[]).filter(row=>!selectedRecords.size||selectedRecords.has(row.recordId??row.id));
      const escape=value=>'"'+String(value??'').replace(/^[=+@-]/,"'$&").replaceAll('"','""')+'"';
      const csv=['编号,时间,触发原因,状态',...rows.map(row=>[row.recordId??row.id,row.recordTime||row.alarmTime,alarmReason(row),row.alarmConfirmed].map(escape).join(','))].join('\r\n');
      save('声纹相机报警.csv',new Blob(['\ufeff'+csv],{type:'text/csv;charset=utf-8'}));
    }else save(resultAction+'.json',new Blob([JSON.stringify(resultData,null,2)],{type:'application/json'}));
  };
  el('ReadStrategy').onclick=async()=>{
    try{
      const settings=catalog[select.value]?.editor==='settings';
      fill(await run(settings?'device-settingsExport':'alarm-strategy'));message(settings?'已载入当前配置':'已载入当前策略');
    }catch(error){message(error.message,true);}
  };
  el('Import').onchange=async()=>{
    try{const file=el('Import').files[0];if(file)fill(JSON.parse(await file.text()));}
    catch(error){message('无法读取策略：'+error.message,true);}
  };
  el('Connection').onsubmit=async event=>{
    event.preventDefault();
    const form=el('Connection'),button=form.querySelector('button');button.disabled=true;
    try{
      await call('/connection',Object.fromEntries(new FormData(form)));
      form.elements.password.value='';connection=await call('/connection');message('已验证并保存设备连接');
    }catch(error){message(error.message,true);}
    finally{button.disabled=false;}
  };
  el('Firmware').onsubmit=async event=>{
    event.preventDefault();
    const form=el('Firmware'),button=form.querySelector('button'),file=form.querySelector('input').files[0];
    if(!file||!window.confirm('将所选固件上传到声纹相机？'))return;
    button.disabled=true;
    try{
      const result=await call('/firmware',undefined,{method:'POST',body:file,
        headers:{'Content-Type':'application/octet-stream','X-Firmware-Name':file.name,'X-Acoustic-Confirm':'upload'}});
      display(result.data);message('固件已上传，等待确认');
    }catch(error){message(error.message,true);}
    finally{button.disabled=false;}
  };
  async function load(){
    try {
      await window.inspectionSessionReady;
      connection=await call('/connection');catalog=await call('/catalog');
      if(connection.host){el('Connection').elements.host.value=connection.host;el('Connection').elements.user.value=connection.user;}
      if(active)show(view);
    }catch(error){message(error.message,true);}
  }
  el('Refresh').onclick=load;
  function syncHomeVideo(){
    const visible=sessionReady&&pageName==='overview'&&!document.hidden;
    if(visible===homeVideoActive)return;
    homeVideoActive=visible;
    stop();
    (visible?homeVideoMount:detailVideoMount).append(videoStage);
    if(visible)startVideo(generation);
  }
  window.addEventListener('inspection:pagechange',event=>{
    if(active&&event.detail.to!=='acoustic'){active=false;stop();}
    pageName=event.detail.to;
    syncHomeVideo();
    homePreview();
    if(pageName==='overview')home();
    if(pageName==='acoustic'){active=true;load();}
  });
  document.addEventListener('visibilitychange',()=>{
    syncHomeVideo();
    homePreview();
    if(active&&view==='live')start();
  });
  setInterval(()=>{
    for(const current of [socket,audio,previewSocket,homeSocket])if(current?.readyState===WebSocket.OPEN)current.send('{"type":"ping"}');
  },20000);
  setInterval(()=>{
    if(!active||view!=='live'||!playing||document.hidden)return;
    const now=Date.now(),bad=Object.keys(streamLabels).filter(channel=>missing.has(channel)||(channel!=='alarm'&&frames[channel]&&now-frames[channel]>5000));
    for(const [key,chart] of charts) {
      const stale=String(bad.includes(chartSource[key]));
      if(chart.parentElement.dataset.stale!==stale)chart.parentElement.dataset.stale=stale;
    }
    if(bad.length)message(bad.map(channel=>streamLabels[channel]).join('、')+' 数据暂不可用，正在恢复',true);
    else if(frames.survey)message('实时数据在线');
    else if(!connection.configured)message('请在设备管理配置相机账号',true);
    else message('正在等待实时数据');
  },500);
  async function home(){
    if(!sessionReady||pageName!=='overview'||document.hidden||Date.now()-homeSurveyAt<4000)return;
    const requested=Date.now();
    try{
      const data=await call('/overview');
      if(pageName==='overview'&&homeSurveyAt<requested)homeLabel(data.spl,data.prpd);
    }
    catch{
      if(pageName==='overview'&&homeSurveyAt<requested){
        homeMissing.add('survey');
        homeLabel(latestHomeSpl,latestHomePrpd);
      }
    }
  }
  function homePreview(){
    if(!sessionReady||pageName!=='overview'||document.hidden){
      const current=homeSocket;homeSocket=null;current?.close();
      homeSurveyAt=0;homeMissing.clear();
      return;
    }
    if(homeSocket)return;
    for(const canvas of homeCharts.values())canvas.dataset.stale='true';
    const current=homeSocket=new WebSocket(wsUrl('?overview=1'));
    current.onclose=()=>{
      if(current!==homeSocket)return;
      homeSocket=null;
      homeMissing.add('survey');homeMissing.add('prpd');
      for(const canvas of homeCharts.values())canvas.dataset.stale='true';
      homeLabel(latestHomeSpl,latestHomePrpd);
    };
    current.onmessage=event=>{
      if(current!==homeSocket)return;
      const packet=JSON.parse(event.data);
      const canvas=homeCharts.get(packet.channel);
      if(packet.state){
        homeMissing.add(packet.channel);
        if(canvas)canvas.dataset.stale='true';
        homeLabel(latestHomeSpl,latestHomePrpd);
      }else if(packet.channel==='survey'){
        homeMissing.delete('survey');
        homeSurveyAt=Date.now();latestHomeSpl=packet.data.result?.maxSpl;
        homeLabel(latestHomeSpl,packet.data.prpdData?.typeString||latestHomePrpd);
      }else if(canvas){
        const channel=packet.channel;
        homeMissing.delete(channel);canvas.dataset.stale='false';
        series[channel]=packet.values;
        metadata[channel]=packet.meta;
        if(channel==='prpd'){
          latestHomePrpd=packet.meta?.typeString;
          if(homeSurveyAt)homeLabel(latestHomeSpl,latestHomePrpd);
        }
        scheduleDraw('home:'+channel);
      }
    };
  }
  window.inspectionSessionReady.then(()=>{
    sessionReady=true;
    syncHomeVideo();home();homePreview();
  }).catch(()=>{});
  setInterval(()=>{homePreview();home();},5000);
})();
