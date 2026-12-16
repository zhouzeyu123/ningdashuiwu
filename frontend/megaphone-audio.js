'use strict';
(() => {
  const el=id=>document.getElementById(id);
  if(!el('megaphoneShout')) return;
  let admin=false, ws=null, stream=null, context=null, source=null, processor=null, sink=null, encoder=null, decoder=null, gain=null;
  let mode=null, pending=[], sending=false, timer=null, beepTimeout=null, head=0, sampleIndex=0, received=0;
  let session=0;
  const state=text=>el('megaphoneAudioState').textContent=text;
  function closeLocal() {
    session++;
    clearInterval(timer);clearTimeout(beepTimeout);timer=beepTimeout=null;
    if(processor)processor.port.onmessage=null;
    try{processor?.disconnect();source?.disconnect();sink?.disconnect();}catch{}
    try{encoder?.close();decoder?.close();}catch{}
    try{stream?.getTracks().forEach(track=>track.stop());}catch{}
    context?.close().catch(()=>{});
    processor=source=sink=encoder=decoder=stream=context=gain=null;
    pending=[];sending=false;head=0;sampleIndex=0;received=0;
    keyHeld=false;
    el('megaphoneMeter').style.width='0%';el('megaphoneRadioCount').textContent='已收 0 帧';
    if(ws){ws.close();ws=null;} mode=null;
  }
  const address=()=>`${location.protocol==='https:'?'wss:':'ws:'}//${location.host}/ws/megaphone`;
  async function connect(nextMode) {
    if(!admin || mode) return;
    mode=nextMode;
    const id=++session;
    try {
      if(nextMode==='shout'){
        if(!window.AudioEncoder || !window.AudioData || !window.AudioWorkletNode || !navigator.mediaDevices?.getUserMedia){
          throw new Error('实时喊话需要 Chrome 或 Edge，并通过 HTTPS 或本机地址打开系统。');
        }
        const acquired=await navigator.mediaDevices.getUserMedia(micOptions());
        if(id!==session){acquired.getTracks().forEach(track=>track.stop());return;}
        stream=acquired;
        stream.getAudioTracks()[0]?.addEventListener('ended',()=>{
          if(id===session){closeLocal();state('麦克风已断开，请重新选择。');}
        });
      }
      const socket=new WebSocket(address());ws=socket;
      socket.binaryType='arraybuffer';
      await new Promise((resolve,reject)=>{
        const timeout=setTimeout(()=>reject(new Error('音频连接超时')),5000);
        socket.onopen=()=>socket.send(JSON.stringify({mode:nextMode==='beep'?'shout':nextMode}));
        socket.onmessage=event=>{
          if(typeof event.data==='string') {
            const response=JSON.parse(event.data);
            if(response.ready){clearTimeout(timeout);resolve();}
          } else if(nextMode==='radio' && decoder?.state==='configured') {
            try{decoder.decode(new EncodedAudioChunk({type:'key',timestamp:sampleIndex++*20000,data:event.data}));}
            catch(error){state(`现场音频解码失败：${error.message}`);}
          }
        };
        socket.onerror=()=>{clearTimeout(timeout);reject(new Error('音频连接失败'));};
        socket.onclose=()=>{clearTimeout(timeout);reject(new Error('音频连接已断开'));if(ws===socket&&mode){closeLocal();state('音频连接已断开。');}};
      });
      if(id!==session) return;
      if(nextMode==='shout'){
        const capture=await startCapture(id);
        if(id===session)state(capture);
        return;
      }
      if(nextMode==='beep') await startBeep();
      else await startPlayback();
      if(id===session)state(nextMode==='beep'?'正在发送测试音':'正在现场收音');
    } catch(error) {if(id===session){closeLocal();state(error.message);}}
  }
  function flush() {
    if(!pending.length || sending || !ws || ws.readyState!==WebSocket.OPEN) return;
    if(ws.bufferedAmount>65536){pending=[];return;}
    const group=pending.splice(0,3), length=group.reduce((n,frame)=>n+frame.length+2,0);
    const data=new Uint8Array(length);let pos=0;
    for(const frame of group){data[pos++]=frame.length>>8;data[pos++]=frame.length&255;data.set(frame,pos);pos+=frame.length;}
    sending=true;
    try{ws.send(data);}finally{sending=false;}
  }
  const bitrate=rate=>rate>=48000?64000:rate>=24000?48000:rate>=16000?32000:16000;
  const opusConfig=rate=>({codec:'opus',sampleRate:rate,numberOfChannels:1,bitrate:bitrate(rate),
    opus:{application:'voip',signal:'voice',frameDuration:20000}});
  async function pickRate(){
    const selected=Number(el('megaphoneRate').value);
    for(const rate of [selected,16000,48000,8000].filter((v,i,a)=>a.indexOf(v)===i)){
      try{if((await AudioEncoder.isConfigSupported(opusConfig(rate))).supported)return rate;}catch{}
    }
    throw new Error('浏览器没有可用的 Opus 编码配置。');
  }
  function makeEncoder(rate){
    const id=session;
    encoder=new AudioEncoder({output:chunk=>{
      if(id!==session)return;
      const frame=new Uint8Array(chunk.byteLength);chunk.copyTo(frame);
      if(frame.length>2000)return;
      if(pending.length>=(mode==='beep'?60:15))pending.shift();
      pending.push(frame);
      if(mode==='shout' && pending.length>=3)flush();
    },error:error=>{if(id===session){closeLocal();state(`编码失败：${error.message}`);}}});
    encoder.configure(opusConfig(rate));
  }
  const micOptions=()=>{
    const clean=el('megaphoneMicClean').checked;
    const audio={channelCount:1,echoCancellation:clean,noiseSuppression:clean,autoGainControl:clean};
    if(el('megaphoneMic').value)audio.deviceId={exact:el('megaphoneMic').value};
    return {audio};
  };
  async function refreshMics(){
    try{
      const devices=await navigator.mediaDevices.enumerateDevices();
      const mics=devices.filter(device=>device.kind==='audioinput'),select=el('megaphoneMic'),keep=select.value;
      select.replaceChildren(new Option('系统默认',''),...mics.map((device,i)=>new Option(device.label||`麦克风 ${i+1}`,device.deviceId)));
      if(mics.some(device=>device.deviceId===keep))select.value=keep;
      state(`找到 ${mics.length} 个麦克风。`);
    }catch(error){state(`读取麦克风失败：${error.message}`);}
  }
  async function startCapture(id) {
    const requested=await pickRate();
    if(id!==session)return;
    const captureContext=context=new AudioContext({sampleRate:requested,latencyHint:'interactive'});
    await captureContext.audioWorklet.addModule('/static/megaphone-capture.js?v=1');
    if(id!==session)return;
    await captureContext.resume();
    if(id!==session)return;
    const rate=captureContext.sampleRate;
    if(rate!==requested)throw new Error('浏览器未能应用选定的喊话采样率。');
    makeEncoder(rate);
    source=captureContext.createMediaStreamSource(stream);
    sink=captureContext.createGain();sink.gain.value=0;sink.connect(captureContext.destination);
    processor=new AudioWorkletNode(captureContext,'megaphone-capture',{channelCount:1,channelCountMode:'explicit'});
    processor.onprocessorerror=()=>{
      if(id===session){closeLocal();state('麦克风采集失败，请重新开始喊话。');}
    };
    processor.port.onmessage=({data})=>{
      if(id!==session || encoder?.state!=='configured')return;
      const audio=new AudioData({format:'f32-planar',sampleRate:rate,numberOfFrames:data.length,numberOfChannels:1,
        timestamp:sampleIndex++*20000,data});
      try{encoder.encode(audio);}finally{audio.close();}
    };
    source.connect(processor);processor.connect(sink);
    timer=setInterval(flush,60);
    const mic=stream.getAudioTracks()[0]?.label||'系统默认麦克风';
    return `正在实时喊话 · ${mic} · ${rate} Hz`;
  }
  async function startBeep(){
    if(!window.AudioEncoder||!window.AudioData)throw new Error('此浏览器不支持 Opus 测试音。');
    const rate=await pickRate(),frameSize=Math.round(rate*.02);
    makeEncoder(rate);timer=setInterval(flush,60);
    for(let frame=0;frame<50;frame++){
      const samples=new Float32Array(frameSize);
      for(let i=0;i<frameSize;i++)samples[i]=Math.sin(2*Math.PI*1000*(frame*frameSize+i)/rate)*.25;
      const audio=new AudioData({format:'f32-planar',sampleRate:rate,numberOfFrames:frameSize,numberOfChannels:1,timestamp:frame*20000,data:samples});
      encoder.encode(audio);audio.close();
    }
    await encoder.flush();
    beepTimeout=setTimeout(()=>{if(mode==='beep'){closeLocal();state('测试音已发送，请现场确认。');}},1250);
  }
  async function startPlayback() {
    if(!window.AudioDecoder || !window.EncodedAudioChunk) throw new Error('此浏览器不支持现场音频解码。');
    context=new AudioContext();await context.resume();
    gain=context.createGain();gain.gain.value=Number(el('megaphonePlayVolume').value)/100;gain.connect(context.destination);
    decoder=new AudioDecoder({output:audio=>{
      try{
        const pcm=new Float32Array(audio.numberOfFrames);
        audio.copyTo(pcm,{planeIndex:0,format:'f32-planar'});
        const buffer=context.createBuffer(1,pcm.length,audio.sampleRate);
        buffer.copyToChannel(pcm,0);
        const peak=pcm.reduce((value,sample)=>Math.max(value,Math.abs(sample)),0);
        el('megaphoneMeter').style.width=`${Math.min(100,Math.round(peak*150))}%`;
        el('megaphoneRadioCount').textContent=`已收 ${++received} 帧`;
        const player=context.createBufferSource();player.buffer=buffer;player.connect(gain);
        head=Math.max(head,context.currentTime+.05);
        if(head-context.currentTime<.7){player.start(head);head+=buffer.duration;}
      } finally {audio.close();}
    },error:error=>state(`现场收音解码失败：${error.message}`)});
    let rate=48000;
    if(!(await AudioDecoder.isConfigSupported({codec:'opus',sampleRate:rate,numberOfChannels:1})).supported)rate=16000;
    decoder.configure({codec:'opus',sampleRate:rate,numberOfChannels:1});
  }
  el('megaphoneShout').onclick=()=>connect('shout');
  el('megaphoneShoutStop').onclick=()=>{closeLocal();state('实时喊话已停止。');};
  el('megaphoneRadio').onclick=()=>connect('radio');
  el('megaphoneRadioStop').onclick=()=>{closeLocal();state('现场收音已停止。');};
  el('megaphoneMicRefresh').onclick=refreshMics;
  el('megaphoneMicTest').onclick=async()=>{
    try{const test=await navigator.mediaDevices.getUserMedia(micOptions());const track=test.getAudioTracks()[0];
      test.getTracks().forEach(item=>item.stop());await refreshMics();state(`麦克风可用：${track?.label||'系统默认'}。`);}
    catch(error){state(`麦克风测试失败：${error.message}`);}
  };
  el('megaphoneBeep').onclick=()=>connect('beep');
  el('megaphoneOpenWindow').onclick=()=>window.open(location.href,'_blank','noopener');
  const ptt=el('megaphonePtt');let keyHeld=false;
  ptt.addEventListener('pointerdown',event=>{
    if(!admin)return;
    event.preventDefault();ptt.setPointerCapture?.(event.pointerId);connect('shout');
  });
  for(const name of ['pointerup','pointercancel','lostpointercapture'])ptt.addEventListener(name,()=>{
    if(mode==='shout'){closeLocal();state('实时喊话已停止。');}
  });
  document.addEventListener('keydown',event=>{
    if(event.code!=='Space'||event.repeat||keyHeld||el('page-megaphone').hidden||
        ['INPUT','TEXTAREA','SELECT','BUTTON'].includes(document.activeElement?.tagName))return;
    event.preventDefault();keyHeld=true;connect('shout');
  });
  document.addEventListener('keyup',event=>{
    if(event.code!=='Space'||!keyHeld)return;
    event.preventDefault();keyHeld=false;
    if(mode==='shout'){closeLocal();state('实时喊话已停止。');}
  });
  el('megaphonePlayVolume').oninput=()=>{
    const value=Number(el('megaphonePlayVolume').value);
    el('megaphonePlayVolumeValue').textContent=`${value}%`;
    if(gain)gain.gain.value=value/100;
  };
  window.addEventListener('inspection:pagechange',event=>{if(event.detail.from==='megaphone')closeLocal();});
  window.addEventListener('pagehide',closeLocal);
  (window.inspectionSessionReady || Promise.resolve(window.inspectionAccess)).then(account=>{
    admin=(!account.public_mode && !account.local_auth) || account.admin_full;
    for(const id of ['megaphoneShout','megaphoneShoutStop','megaphoneRadio','megaphoneRadioStop','megaphoneMicRefresh','megaphoneMicTest','megaphoneBeep','megaphonePtt','megaphoneOpenWindow'])el(id).disabled=!admin;
  });
})();
