'use strict';
// YA-4C device adapter. The inspection product owns its UI and access policy.
const http = require('node:http');
const net = require('node:net');
const crypto = require('node:crypto');
const token = process.env.MEGAPHONE_BRIDGE_TOKEN || '';
if (token.length < 32) throw new Error('bridge token is required');
const ip = process.env.MEGAPHONE_DEVICE_IP || '192.168.144.27';
const devicePort = Number(process.env.MEGAPHONE_DEVICE_PORT || 8519);
const port = Number(process.env.MEGAPHONE_BRIDGE_PORT || 18090);
const filePort = Number(process.env.MEGAPHONE_FILE_PORT || 8222);
const pitchPort = Number(process.env.MEGAPHONE_PITCH_PORT || 12345);
let socket = null, retry = null, failures = 0, closing = false;
let connected = false, lastSeen = 0, connectedAt = 0, received = '', paused = false;
let state = {volume_real: null, volume_limit: null, temperature_c: null};
let lights = {on: null, brightness: 30, flash: null, redblue: null};
let lightTiltAngle = null;
const PITCH_HOME_SETTLE_MS = 600;
let pitchAngle = null;
let pitchSocket = null, pitchConnecting = null, pitchTimer = null, pitchGeneration = 0;
let pitchSpeedMs = 80, pitchTarget = null, pitchMoving = false;
let redblueGeneration = 0, redblueTimer = null;
let pendingLightReset = false;
let radioOn = false, radioQueue = [], radioWaiter = null, shoutUntil = 0;
const SHOUT_HEAD = Buffer.from('[42]');
const SHOUT_FRAME_MS = 20;
const SHOUT_PREROLL_MS = 60;
const SHOUT_MAX_FRAMES = 15;
let shoutQueue = [], shoutTimer = null, shoutDue = 0, shoutGeneration = 0;
let binaryBuffer = Buffer.alloc(0);
let eventId=0;const events=[];
const maxAge = 7000;
function record(message){
  events.push({id:++eventId,time:new Date().toISOString(),message});
  if(events.length>100)events.shift();
}

function snapshot() {
  const age = lastSeen ? Date.now() - lastSeen : null;
  return {service: 'inspection-megaphone', version: 1, connected,
    online: connected && age !== null && age <= maxAge,
    stale: !connected || age === null || age > maxAge,
    last_seen: lastSeen ? new Date(lastSeen).toISOString() : null,
    state: {...state}, lights: {...lights}, light_tilt_commanded: lightTiltAngle, pitch_angle_commanded: pitchAngle,
    pitch_target: pitchTarget, pitch_moving: pitchMoving, pitch_ready: connected && !pitchMoving && pitchAngle !== null,
    pitch_speed_ms: pitchSpeedMs, paused,
    device: {ip, port: devicePort}, confirmed_playback: false};
}
function scheduleRetry() {
  if (closing || paused || retry) return;
  retry = setTimeout(() => { retry = null; connect(); }, Math.min(15000, 1000 * 2 ** Math.min(failures++, 4)));
}
function parse(chunk) {
  if (radioOn) {
    binaryBuffer = Buffer.concat([binaryBuffer, chunk]);
    if (binaryBuffer.length > 65536) {binaryBuffer=Buffer.alloc(0);socket?.destroy();return;}
    const audioMark=Buffer.from('[40]'), statusMark=Buffer.from('[99]');
    while(binaryBuffer.length) {
      const a=binaryBuffer.indexOf(audioMark), s=binaryBuffer.indexOf(statusMark);
      if(s>=0 && (a<0 || s<a)) {
        const end=binaryBuffer.indexOf(0x7d,s+4); // Closing brace of the flat status object.
        if(end<0) {binaryBuffer=binaryBuffer.subarray(s);break;}
        let after=end+1;
        if(binaryBuffer[after]===0x22) after++;
        received+=binaryBuffer.subarray(s,after).toString('utf8');
        parseStatus();
        binaryBuffer=binaryBuffer.subarray(after);
      } else if(a>=0) {
        const nextAudio=binaryBuffer.indexOf(audioMark,a+4);
        const nextStatus=binaryBuffer.indexOf(statusMark,a+4);
        const next=nextAudio<0 ? nextStatus : nextStatus<0 ? nextAudio : Math.min(nextAudio,nextStatus);
        if(next<0) {binaryBuffer=binaryBuffer.subarray(a);break;}
        const audio=binaryBuffer.subarray(a+4,next);
        if(audio.length>0 && audio.length<=2000) {
          if(radioQueue.length>=24) radioQueue.shift();
          radioQueue.push(audio.toString('base64'));
          if(radioWaiter){radioWaiter();radioWaiter=null;}
        }
        binaryBuffer=binaryBuffer.subarray(next);
      } else {binaryBuffer=binaryBuffer.subarray(Math.max(0,binaryBuffer.length-3));break;}
    }
    return;
  }
  received += chunk.toString('utf8');
  parseStatus();
}
function parseStatus() {
  // Reports contain a flat JSON object, optionally wrapped in extra quotes.
  const expression = /\[99\]"?(\{[^\r\n]*?\})"?/g;
  let match, consumed = 0;
  while ((match = expression.exec(received))) {
    consumed = expression.lastIndex;
    try {
      const row = JSON.parse(match[1]);
      const temperature = Number(row.temperature);
      if (typeof row.volume_real !== 'number' || !Number.isFinite(row.volume_real) || row.volume_real < 0 || row.volume_real > 100 ||
          typeof row.volume_limit !== 'number' || !Number.isFinite(row.volume_limit) || row.volume_limit < 0 || row.volume_limit > 100 ||
          row.temperature == null || !Number.isFinite(temperature)) continue;
      state = {volume_real: row.volume_real, volume_limit: row.volume_limit, temperature_c: temperature};
      if(!lastSeen)record('收到设备状态上报');
      lastSeen = Date.now();
    } catch (_) { /* Keep the last valid report; freshness will expire. */ }
  }
  if (consumed) received = received.slice(consumed);
  if (received.length > 16384) { received = ''; socket?.destroy(); }
}
function connect() {
  if (closing || paused || socket) return;
  const current = net.createConnection({host: ip, port: devicePort});
  socket = current;
  current.setNoDelay(true);
  const deadline = setTimeout(() => current.destroy(), 5000);
  current.on('connect', () => {
    clearTimeout(deadline);
    if (socket !== current) return;
    connected = true; connectedAt = Date.now(); failures = 0; lastSeen = 0; received = '';
    record('控制端口已连接');
    // Reconnection never resumes an old looped announcement.
    current.write('[17]');
    if(pendingLightReset){
      pendingLightReset=false;
      setTimeout(async()=>{
        if(socket!==current || !connected)return;
        try{await send(framed(7,0));await send(framed(3,0));await send(framed(7,0));}catch(_){}
      },700);
    }
  });
  current.on('data', chunk => { if (socket === current) parse(chunk); });
  current.on('error', () => {});
  current.on('close', () => {
    clearTimeout(deadline);
    if (socket !== current) return;
    connected = false; socket = null; lastSeen = 0; received = '';
    record('控制端口已断开');
    radioOn = false; radioQueue = []; binaryBuffer = Buffer.alloc(0);
    clearShout();
    stopPitch();pitchAngle=null;pitchSocket?.destroy();pitchSocket=null;
    scheduleRetry();
  });
}
const watchdog = setInterval(() => {
  if (connected && Date.now() - (lastSeen || connectedAt) > maxAge) socket?.destroy();
}, 1000);

function respond(res, code, data) {
  res.writeHead(code, {'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store'});
  res.end(JSON.stringify(data));
}
async function readJson(req) {
  const chunks = []; let total = 0;
  for await (const chunk of req) {
    total += chunk.length;
    if (total > 16384) throw new Error('request too large');
    chunks.push(chunk);
  }
  const data = JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}');
  if (!data || Array.isArray(data) || typeof data !== 'object') throw new Error('JSON object required');
  return data;
}
function send(command) {
  const current = socket;
  if (!connected || !current || current.destroyed || current.writableLength > 8192) throw new Error('device unavailable');
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('write timeout; outcome unknown')), 1000);
    current.write(Buffer.isBuffer(command) ? command : Buffer.from(command, 'utf8'), error => {
      clearTimeout(timer);
      error ? reject(error) : resolve();
    });
  });
}
function clearShout() {
  shoutGeneration++;
  clearTimeout(shoutTimer);
  shoutTimer = null;
  shoutQueue = [];
  shoutUntil = 0;
}
async function sendShoutFrame(generation) {
  if (generation !== shoutGeneration) return;
  if (!shoutQueue.length || Date.now() > shoutUntil) {
    shoutTimer = null;
    shoutQueue = [];
    return;
  }
  const sentAt = performance.now();
  try {
    await send(Buffer.concat([SHOUT_HEAD, shoutQueue.shift()]));
  } catch (_) {
    if (generation === shoutGeneration) {
      clearShout();
      record('实时喊话发送中断，请重新开始');
    }
    return;
  }
  if (generation !== shoutGeneration) return;
  // Recover from a late timer without sending several frames back-to-back.
  shoutDue = Math.max(shoutDue + SHOUT_FRAME_MS, sentAt + SHOUT_FRAME_MS - 5);
  const delay = Math.max(1, Math.ceil(shoutDue - performance.now()));
  shoutTimer = setTimeout(() => sendShoutFrame(generation), delay);
}
function queueShoutFrames(frames) {
  shoutQueue.push(...frames);
  if (shoutQueue.length > SHOUT_MAX_FRAMES) shoutQueue.splice(0, shoutQueue.length - SHOUT_MAX_FRAMES);
  if (shoutTimer !== null) return;
  const generation = shoutGeneration;
  shoutDue = performance.now() + SHOUT_PREROLL_MS;
  shoutTimer = setTimeout(() => sendShoutFrame(generation), SHOUT_PREROLL_MS);
}
function framed(id, value) {
  const payload = Buffer.isBuffer(value) ? value : Buffer.from(Array.isArray(value) ? value : [value]);
  const body = Buffer.concat([Buffer.from([payload.length, id]), payload]);
  let crc = 0;
  for (const byte of body) {
    crc ^= byte;
    for (let bit = 0; bit < 8; bit++) crc = (crc >> 1) ^ (crc & 1 ? 0x8c : 0);
  }
  return Buffer.from([0x8d, ...body, crc]);
}
async function files() {
  const response = await fetch(`http://${ip}:${filePort}/fetch-files`, {signal:AbortSignal.timeout(3000)});
  if (!response.ok) throw new Error('file service unavailable');
  const raw = await response.text();
  if (raw.length > 65536) throw new Error('file list too large');
  const result = JSON.parse(raw);
  if (result.code !== 0 || !Array.isArray(result.data)) throw new Error('file list invalid');
  return result.data.filter(name => typeof name === 'string' && name.length <= 200);
}
async function readRaw(req, limit) {
  const chunks=[];let size=0;
  for await (const chunk of req) {
    size+=chunk.length;
    if(size>limit) throw new Error('request too large');
    chunks.push(chunk);
  }
  return Buffer.concat(chunks);
}
async function deviceFile(path, init) {
  const response=await fetch(`http://${ip}:${filePort}${path}`,{...init,signal:AbortSignal.timeout(30000)});
  const raw=await response.text();
  if(raw.length>65536) throw new Error('file service response too large');
  const result=JSON.parse(raw);
  if(!response.ok || result.code!==0) throw new Error('file service rejected request');
  return result;
}
function validName(name) {
  return typeof name === 'string' && name.length > 0 && Buffer.byteLength(name) <= 240 &&
    !/[\x00-\x1f\x7f]|\[\d{1,3}\]|[/\\]/.test(name) && name !== '.' && name !== '..';
}
function ensurePitch() {
  if(pitchSocket && !pitchSocket.destroyed) return Promise.resolve(pitchSocket);
  if(pitchConnecting) return pitchConnecting;
  pitchConnecting=new Promise((resolve,reject)=>{
    const channel=net.createConnection({host:ip,port:pitchPort});
    const timer=setTimeout(()=>channel.destroy(new Error('pitch timeout')),3000);
    channel.once('connect',()=>{clearTimeout(timer);pitchSocket=channel;resolve(channel);});
    channel.once('error',error=>{clearTimeout(timer);reject(error);});
    channel.on('error',()=>{});
    channel.on('close',()=>{
      clearTimeout(timer);
      reject(new Error('pitch connection closed'));
      if(pitchSocket===channel){pitchSocket=null;stopPitch();pitchAngle=null;}
    });
  }).finally(()=>{pitchConnecting=null;});
  return pitchConnecting;
}
async function sendPitch(angle, generation=pitchGeneration) {
  const channel=await ensurePitch();
  if(generation!==pitchGeneration || !connected || paused)return false;
  await new Promise((resolve,reject)=>channel.write(Buffer.from([0x8d,80+angle]),error=>error?reject(error):resolve()));
  return generation===pitchGeneration;
}
function stopPitch() {
  ++pitchGeneration;clearTimeout(pitchTimer);pitchTimer=null;pitchMoving=false;
}
function movePitch(current,target,speed,recover=false) {
  stopPitch();
  const generation=pitchGeneration;
  pitchTarget=target;pitchSpeedMs=speed;pitchMoving=true;
  let position=current;
  const destinations=recover?[0,target]:[target];
  let destinationIndex=0;
  const tick=async()=>{
    if(generation!==pitchGeneration) return;
    if(!connected || paused){stopPitch();pitchAngle=null;record('喊话器俯仰因断线停止');return;}
    const destination=destinations[destinationIndex];
    if(position===destination){
      destinationIndex++;
      if(destinationIndex===destinations.length){pitchMoving=false;pitchTimer=null;record('喊话器俯仰指令序列已下发完毕');return;}
      pitchTimer=setTimeout(tick,recover?PITCH_HOME_SETTLE_MS:speed);return;
    }
    let next=0, delay=PITCH_HOME_SETTLE_MS;
    if(position!==null){
      const remain=destination-position;
      const step=Math.min(Math.abs(remain),Math.abs(remain)>30?4:Math.abs(remain)>12?2:1);
      next=position+Math.sign(remain)*step;
      delay=speed;
    }
    try{
      if(!await sendPitch(next,generation))return;
      position=next;pitchAngle=next;pitchTimer=setTimeout(tick,delay);
    }catch(_){
      if(generation!==pitchGeneration)return;
      stopPitch();pitchAngle=null;record('喊话器俯仰下发失败');
    }
  };
  pitchTimer=setTimeout(tick,0);
}
async function clearRedBlueImmediate() {
  const generation=++redblueGeneration;
  clearTimeout(redblueTimer);
  await send(framed(7,0));
  await send(framed(3,0));
  lights.redblue=0;lights.flash=false;
  return generation;
}
async function closeRedBlue() {
  const generation=await clearRedBlueImmediate();
  redblueTimer=setTimeout(async()=>{
    if(generation!==redblueGeneration || !connected) return;
    try {
      await send(framed(7,1));
      await new Promise(resolve=>setTimeout(resolve,160));
      if(generation!==redblueGeneration || !connected)return;
      await send(framed(7,0));
      await new Promise(resolve=>setTimeout(resolve,180));
      if(generation!==redblueGeneration || !connected)return;
      await send(framed(3,0));
      await new Promise(resolve=>setTimeout(resolve,180));
      if(generation!==redblueGeneration || !connected)return;
      await send(framed(7,0));
    }
    catch (_) {}
  },350);
}
function reconnect() {
  clearShout();
  paused=false;
  if(retry){clearTimeout(retry);retry=null;}
  if(socket && !socket.destroyed) socket.destroy();
  else {socket=null;connect();}
}
const server = http.createServer(async (req, res) => {
  const candidate = Buffer.from(String(req.headers['x-bridge-token'] || ''));
  const expected = Buffer.from(token);
  if (req.headers.origin || candidate.length !== expected.length || !crypto.timingSafeEqual(candidate, expected))
    return respond(res, 403, {error: 'forbidden'});
  const route = req.url.split('?')[0];
  if (req.method === 'GET' && route === '/api/status') return respond(res, 200, snapshot());
  if (req.method === 'GET' && route === '/api/events') {
    const since=Number(new URL(req.url,'http://localhost').searchParams.get('since')||0);
    if(!Number.isSafeInteger(since)||since<0)return respond(res,400,{error:'invalid cursor'});
    return respond(res,200,{events:events.filter(event=>event.id>since),latest_id:eventId});
  }
  if (req.method === 'GET' && route === '/api/files') {
    try { return respond(res, 200, {files:await files()}); }
    catch (_) { return respond(res, 503, {error:'设备文件服务不可用'}); }
  }
  if (req.method === 'GET' && route === '/api/radio/next') {
    if (!radioOn) return respond(res, 409, {error:'收音未开启'});
    if (!radioQueue.length) await Promise.race([new Promise(resolve=>radioWaiter=resolve),new Promise(resolve=>setTimeout(resolve,700))]);
    return respond(res,200,{frames:radioQueue.splice(0,8)});
  }
  if (req.method === 'POST' && route === '/api/files/upload') {
    try {
      const name=decodeURIComponent(String(req.headers['x-file-name']||''));
      if(!validName(name) || !/\.(mp3|wav|flac|aac|m4a)$/i.test(name)) return respond(res,400,{error:'文件名或格式无效'});
      const raw=await readRaw(req,10*1024*1024);
      if(!raw.length) return respond(res,400,{error:'文件为空'});
      const form=new FormData();form.append('file',new Blob([raw]),name);
      await deviceFile('/upload-file',{method:'POST',body:form});
      record('音频文件上传成功');
      return respond(res,200,{accepted:true,execution_confirmed:true});
    } catch (_) {return respond(res,503,{error:'设备文件上传失败'});}
  }
  if (req.method !== 'POST' || !['/api/volume', '/api/tts', '/api/tts/stop', '/api/files/play', '/api/files/stop', '/api/files/delete', '/api/alarm', '/api/light', '/api/light/alloff', '/api/light/hardoff', '/api/light/recover', '/api/light/tilt', '/api/pitch', '/api/pitch/home', '/api/pitch/target', '/api/pitch/run', '/api/pitch/stop', '/api/pitch/recover', '/api/pitch/speed', '/api/radio', '/api/shout/start', '/api/shout/chunk', '/api/shout/stop', '/api/connection', '/api/raw'].includes(route))
    return respond(res, 404, {error: 'not found'});
  let data, command;
  try {
    data = await readJson(req);
    if (route === '/api/volume') {
      if (!Number.isInteger(data.value) || data.value < 0 || data.value > 100) throw new Error('volume must be 0..100');
      command = `[14]${data.value.toString(16).toUpperCase().padStart(2, '0')}`;
    } else if (route === '/api/tts') {
      if (typeof data.text !== 'string' || !data.text.trim() || [...data.text].length > 200 ||
          /[\x00-\x1f\x7f]|\[\d{1,3}\]/.test(data.text)) throw new Error('invalid text');
      if (![0, 1].includes(data.voice) || typeof data.loop !== 'boolean') throw new Error('invalid voice or loop');
      command = `[${data.loop ? 32 : 31}]${data.voice}${data.text.trim()}`;
    } else if (route === '/api/files/play') {
      if (!validName(data.name) || typeof data.loop !== 'boolean') throw new Error('invalid file');
      const available = await files();
      if (!available.includes(data.name)) return respond(res, 404, {error:'设备中没有这个文件'});
      command = `[12]${data.loop ? 1 : 0}${data.name}`;
    } else if (route === '/api/files/delete') {
      if(!validName(data.name)) throw new Error('invalid file');
      const available=await files();
      if(!available.includes(data.name)) return respond(res,404,{error:'设备中没有这个文件'});
      try{await deviceFile('/del-file',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},body:new URLSearchParams({filename:data.name}).toString()});}
      catch(_){return respond(res,503,{error:'设备文件删除失败'});}
      record('音频文件删除成功');
      return respond(res,200,{accepted:true,execution_confirmed:true});
    } else if (route === '/api/files/stop') command = '[13]';
    else if (route === '/api/alarm') {
      if (typeof data.on !== 'boolean') throw new Error('invalid alarm');
      command = data.on ? '[18]' : '[19]';
    } else if (route === '/api/light') {
      if (!['on','brightness','flash','redblue'].includes(data.kind)) throw new Error('invalid light');
      if (data.kind === 'redblue' && (!Number.isInteger(data.value) || data.value < 0 || data.value > 16)) throw new Error('invalid mode');
      if (data.kind === 'brightness' && (!Number.isInteger(data.value) || data.value < 0 || data.value > 100)) throw new Error('invalid brightness');
      if (['on','flash'].includes(data.kind) && typeof data.value !== 'boolean') throw new Error('invalid switch');
      command = framed({on:1,brightness:2,flash:3,redblue:7}[data.kind], Number(data.value));
    } else if (route === '/api/light/hardoff') {
      if(Object.keys(data).length) throw new Error('invalid parameters');
      if(!snapshot().online)return respond(res,503,{error:'设备离线'});
      const generation=++redblueGeneration;
      clearTimeout(redblueTimer);
      const steps=[[0,framed(7,0)],[1200,framed(7,Buffer.alloc(0))],[2400,framed(7,255)],
                   [3600,framed(1,0)],[4800,framed(3,0)],[5200,framed(7,0)]];
      for(const [delay,frame] of steps)setTimeout(()=>{
        if(generation===redblueGeneration && connected)send(frame).catch(()=>{});
      },delay);
      lights.redblue=0;lights.on=false;lights.flash=false;
      return respond(res,200,{accepted:true,execution_confirmed:false});
    } else if (route === '/api/light/alloff' || route === '/api/light/recover') {
      if(Object.keys(data).length) throw new Error('invalid parameters');
      if(!snapshot().online)return respond(res,503,{error:'设备离线'});
      try{await clearRedBlueImmediate();await send(framed(1,0));lights.on=false;}
      catch(_){return respond(res,503,{error:'灭灯指令未确认'});}
      if(route==='/api/light/recover') {
        // The device firmware clears latched effects after a short TCP disconnect.
        pendingLightReset=true;paused=true;socket?.destroy();
        setTimeout(()=>reconnect(),1800);
      }
      return respond(res,200,{accepted:true,execution_confirmed:false});
    } else if (route === '/api/light/tilt') {
      if(!Number.isInteger(data.angle) || data.angle < -30 || data.angle > 70) throw new Error('invalid tilt');
      command=framed(9,[0xff,100+data.angle]);
    } else if (route === '/api/connection') {
      if(typeof data.on!=='boolean') throw new Error('invalid connection');
      if(data.on) reconnect();
      else {paused=true;if(retry){clearTimeout(retry);retry=null;}socket?.destroy();pitchSocket?.destroy();stopPitch();pitchAngle=null;}
      return respond(res,200,{accepted:true,execution_confirmed:false});
    } else if (route === '/api/raw') {
      if(typeof data.hex!=='boolean' || typeof data.value!=='string') throw new Error('invalid raw command');
      if(data.hex) {
        const hex=data.value.replace(/\s+/g,'');
        if(!/^(?:[0-9a-fA-F]{2}){1,64}$/.test(hex)) throw new Error('invalid raw bytes');
        command=Buffer.from(hex,'hex');
      } else {
        if(!/^\[(?:\d{1,3})\][^\x00-\x1f\x7f]{0,200}$/.test(data.value)) throw new Error('invalid raw text');
        command=data.value;
      }
    } else if (route === '/api/pitch/speed') {
      if(![45,80,120].includes(data.ms)) throw new Error('invalid pitch speed');
      pitchSpeedMs=data.ms;
      return respond(res,200,{accepted:true,execution_confirmed:false,speed_ms:data.ms});
    } else if (route === '/api/pitch/stop') {
      if(Object.keys(data).length) throw new Error('invalid parameters');
      stopPitch();pitchAngle=null;return respond(res,200,{accepted:true,execution_confirmed:false});
    } else if (route === '/api/pitch/home' || route === '/api/pitch/target') {
      const home=route.endsWith('/home');
      const target=home?0:data.target;
      if(Object.keys(data).length!==(home?0:1) || !Number.isInteger(target) || target<0 || target>140)
        throw new Error('invalid pitch motion');
      if(!snapshot().online)return respond(res,503,{error:'设备离线'});
      if(pitchMoving)return respond(res,409,{error:'俯仰正在移动，请稍候'});
      if(!home && pitchAngle===null)return respond(res,409,{error:'请先回默认角度'});
      const current=home && pitchAngle===0 ? null : pitchAngle;
      movePitch(current,target,pitchSpeedMs);
      return respond(res,200,{accepted:true,execution_confirmed:false});
    } else if (route === '/api/pitch/run' || route === '/api/pitch/recover') {
      if(!snapshot().online || !Number.isInteger(data.current) || !Number.isInteger(data.target) ||
          data.current<0 || data.current>140 || data.target<0 || data.target>140 ||
          ![45,80,120].includes(data.speed_ms)) throw new Error('invalid pitch motion');
      if(pitchMoving)return respond(res,409,{error:'俯仰正在移动，请先停止'});
      if(pitchAngle!==null && data.current!==pitchAngle) return respond(res,409,{error:'先核对当前角度'});
      movePitch(data.current,data.target,data.speed_ms,route.endsWith('/recover'));
      record(`喊话器俯仰开始向 ${data.target}° 分步移动`);
      return respond(res,200,{accepted:true,execution_confirmed:false});
    } else if (route === '/api/radio') {
      if(typeof data.on!=='boolean') throw new Error('invalid radio');
      command=data.on?'[40]':'[41]';
    } else if (route === '/api/shout/start') {
      if(!snapshot().online) return respond(res,503,{error:'设备离线'});
      clearShout();
      shoutUntil=Date.now()+3000;
      return respond(res,200,{accepted:true,execution_confirmed:false});
    } else if (route === '/api/shout/stop') {
      clearShout();
      return respond(res,200,{accepted:true,execution_confirmed:false});
    } else if (route === '/api/shout/chunk') {
      if(Date.now()>shoutUntil || !snapshot().online || !Array.isArray(data.frames) || data.frames.length<1 || data.frames.length>4) throw new Error('invalid shout');
      const frames=data.frames.map(value=>Buffer.from(value,'base64'));
      if(frames.some(frame=>frame.length<1 || frame.length>2000)) throw new Error('invalid opus frame');
      shoutUntil=Date.now()+3000;
      queueShoutFrames(frames);
      return respond(res,200,{accepted:true,execution_confirmed:false});
    } else if (route === '/api/pitch') {
      if (!snapshot().online) return respond(res, 503, {error:'设备离线'});
      if (pitchMoving) return respond(res,409,{error:'俯仰正在移动，请先停止'});
      if (!Number.isInteger(data.current) || !Number.isInteger(data.target) ||
          data.current < 0 || data.current > 140 || data.target < 0 || data.target > 140) throw new Error('invalid pitch');
      if (pitchAngle !== null && data.current !== pitchAngle) return respond(res, 409, {error:'先核对当前角度'});
      if (Math.abs(data.target - data.current) > 10) return respond(res, 400, {error:'每次最多移动10度'});
      try {
        if(!await sendPitch(data.target))return respond(res,409,{error:'俯仰已停止'});
        pitchAngle=data.target;return respond(res,200,{accepted:true,execution_confirmed:false});
      }
      catch (_) { return respond(res, 503, {error:'俯仰指令未确认'}); }
    } else command = '[17]';
  } catch (_) { return respond(res, 400, {error: 'invalid parameters'}); }
  if (!['/api/tts/stop','/api/files/stop'].includes(route) && !snapshot().online) return respond(res, 503, {error: 'device status stale or offline'});
  try {
    if (route === '/api/light' && data.kind === 'on' && data.value) {
      await send(framed(2, lights.brightness ?? 30));
    }
    if (route === '/api/light' && data.kind === 'redblue') {
      const previous=lights.redblue;
      if(data.value===0) {
        await closeRedBlue();
        if(previous>5){pendingLightReset=true;paused=true;socket?.destroy();setTimeout(()=>reconnect(),1800);}
      } else {
        ++redblueGeneration;clearTimeout(redblueTimer);
        await send(framed(7,0));
        await new Promise(resolve=>setTimeout(resolve,130));
        await send(framed(7,1));
        if(data.value!==1){await new Promise(resolve=>setTimeout(resolve,170));await send(command);}
        lights.redblue=data.value;lights.flash=false;
      }
    } else await send(command);
    if(route==='/api/radio') {radioOn=data.on;radioQueue=[];binaryBuffer=Buffer.alloc(0);}
    if (route === '/api/light' && data.kind !== 'redblue') lights[data.kind] = data.value;
    if (route === '/api/light/tilt') lightTiltAngle=data.angle;
    if (route === '/api/light' && data.kind === 'on' && !data.value) {
      await send(framed(3,0)); lights.flash=false;
    }
    respond(res, 200, {ok: true, accepted: true, execution_confirmed: false});
  } catch (_) { respond(res, 503, {error: 'device write not confirmed; do not retry automatically', outcome: 'unknown'}); }
});
server.requestTimeout = 35000;
server.headersTimeout = 5000;
server.listen(port, '127.0.0.1', () => {
  console.info(`${new Date().toISOString()} Megaphone bridge listening on 127.0.0.1:${port}`);
  connect();
});
server.on('error', error => { console.error(`${new Date().toISOString()} Megaphone bridge port ${port}: ${error.code}`); process.exit(1); });
function shutdown() {
  if (closing) return;
  closing = true; clearTimeout(retry); clearInterval(watchdog);
  clearShout();
  stopPitch();pitchSocket?.destroy();
  if (connected) { try { socket.write('[17]'); } catch (_) {} }
  socket?.destroy(); server.close(); setTimeout(() => process.exit(0), 200).unref();
}
process.on('SIGINT', shutdown); process.on('SIGTERM', shutdown);
// The parent owns this pipe. Windows closes it even if the backend is killed.
if (process.env.MEGAPHONE_PARENT_MANAGED === '1') {
  process.stdin.on('end', shutdown);
  process.stdin.on('error', shutdown);
  process.stdin.resume();
}
