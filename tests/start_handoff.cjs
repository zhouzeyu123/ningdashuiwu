'use strict';

// Offline UI state machine. All HTTP, telemetry and timers stay inside this fixture.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const read = name => fs.readFileSync(path.join(__dirname, '../frontend', name), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
const success = {ok:true, sent:true, arrived:true, nextRouteToken:'abc'};

async function begin(file, ids = [10,11]) {
  const source = read(file);
  const part = (from, to) => {
    const start = source.indexOf(from), end = source.indexOf(to, start);
    assert.ok(start >= 0 && end > start, from);
    return source.slice(start, end);
  };
  const noop = () => {}, clear = () => '';
  const timers = [], requests = [], position = {valid:true, posX:0, posY:0, posZ:0, navTimeout:120};
  const saved = ids && {id:3, name:'test', waypointIds:ids};
  const ctx = vm.createContext({
    window:{}, AbortController, performance, navCheckRequired:false, navCheckHint:'',
    routeMode:!!ids, pickerFloor:{displayName:'110'}, modal:{hidden:false}, pickerMapImage:{},
    pickerPickingYaw:false, pickerLoadId:1, minClearanceM:null, routeLoadError:'', waypointRequest:null,
    selectedNavTarget:ids ? null : {id:10}, activeAction:null, selectedRoute:() => saved,
    pointsInOrder:ids => ids.map(id => ({id})), routeChanged:() => false, draftIssue:clear, routeIssue:clear,
    liveIssue:clear, pointLabel:id=>'P'+(id-9), targetSummary:clear, fmtTargetNumber:String,
    navProgress:{}, navNotice:{}, defaultNavNotice:'', cancelNavigationBtn:{}, statusEl:{scrollIntoView:noop},
    routeUI:{steps:{}, status:{scrollIntoView:noop}}, renderPickerMap:noop, controlTarget:() => ({}),
    checkNavigation:noop, setActiveAction:run=>{ctx.activeAction=run;}, setPickerStatus:text=>{ctx.msg=text;},
    robotPose:position, robotPoseTimeoutMs:5000, updateRobotMapLabel:noop, updateNavTargetPanel:noop,
    MapView:{subscribePose:cb=>{ctx.notify=cb; return noop;}},
    setTimeout(fn, ms) { timers.push({fn, ms}); return timers.length; }, clearTimeout:noop,
    fetch(url, options) {
      return new Promise((resolve, reject) => {
        options.signal.addEventListener('abort', () => reject(Object.assign(new Error(), {name:'AbortError'})));
        requests.push({url, body:JSON.parse(options.body), reply:data=>resolve({ok:data.ok,json:async()=>data})});
      });
    }
  });
  vm.runInContext(read('nav_preflight.js'), ctx);
  ctx.window.navPreflight.confirmStart = async () => true;
  vm.runInContext(part('function connectRobotPose()', 'function disconnectRobotPose()') +
    part('async function postControl(', 'function controlTarget(') +
    part('function cancelNavigation()', '  // ---------- 事件（与系统B一致）') + '\nconnectRobotPose();', ctx);
  const done = ctx.startNavigation(saved);
  await tick();
  assert.equal(requests[0]?.url, '/api/nav/point');
  const emit = (phase,step) => ctx.notify({...position,navHandoff:{phase,step}},performance.now());
  return {ctx, emit, timers, requests, done, saved};
}

async function testPage(file) {
  {
    const {ctx, emit, requests, timers, done, saved} = await begin(file);
    const api = ctx.window.navPreflight;
    assert.equal(api.pointTimeout(null), 100000);
    assert.equal(timers[0].ms, 160000);
    for (const preflightVersion of ['20261216-1','20261216-2'])
      assert.match(api.policyLabel({preflightVersion}), /X30/);
    assert.match(api.policyLabel({preflightVersion:'20261216-1'}),/报障即取消/);
    assert.match(api.policyLabel({preflightVersion:'20261216-2'}),/停稳等待/);
    emit('obstacle',1);
    emit('obstacle',1);
    assert.match(ctx.msg,/X30 报告路径有障碍，正在核实停障，等待原厂反馈/);
    assert.match(ctx.msg,/可能自行恢复行走/);
    assert.doesNotMatch(ctx.msg,/已停稳|已请求取消/);
    assert.equal(requests.length,1);
    emit('arrival',1);
    emit('arrival',1);
    await ctx.startNavigation(saved);
    assert.match(ctx.msg,/等待停稳/);
    assert.equal(requests.length,1);
    requests[0].reply(success);
    await tick();
    assert.equal(requests.length,2);
    assert.equal(requests[1].body.routeIndex,1);
    assert.equal(requests[1].body.routeToken,'abc');
    assert.equal(requests[1].body.ObsMode,0);
    assert.equal(requests[1].body.Speed,1);
    emit('settling',2);
    emit('arrival',1);
    assert.match(ctx.msg,/已到达 1 .*第 2 步尚未下发/);
    emit('arrival',2);
    assert.match(ctx.msg,/第 2 .*等待停稳/);
    requests[1].reply(success);
    await done;
    assert.match(ctx.msg,/导航完成/);
    assert.equal(requests.length,2);
  }
  {
    const {ctx, emit, requests, timers, done} = await begin(file,null);
    emit('arrival',null);
    assert.match(ctx.msg,/单点导航.*等待停稳/);
    emit('obstacle',null);
    assert.match(ctx.msg,/单点导航.*等待原厂反馈/);
    ctx.cancelNavigation();
    ctx.cancelNavigation();
    assert.equal(requests.length,2);
    assert.equal(requests[1].url,'/api/nav/cancel');
    assert.equal(timers[1].ms,20000);
    requests[1].reply({ok:true,stopped:true,sent:true});
    await done;
    assert.match(ctx.msg,/已确认导航空闲/);
    assert.doesNotMatch(ctx.msg,/尚未确认机器狗停止|超时/);
  }
  for (const flag of ['dispatchPrevented','continuationCancelled']) {
    const {ctx, emit, requests, done} = await begin(file);
    requests[0].reply(success);
    await tick();
    emit('settling',2);
    ctx.cancelNavigation();
    requests[2].reply({ok:true,stopped:false,sent:false,[flag]:true});
    requests[1].reply({ok:false,sent:false,stopped:false});
    await done;
    assert.match(ctx.msg,/已确认到达 1\/2 点，本次目标未发送。尚未确认机器狗停止/);
    assert.equal(requests.length,3);
    assert.equal(ctx.navCheckRequired,true);
  }
  {
    const {ctx, requests, done} = await begin(file);
    ctx.cancelNavigation();
    requests[0].reply(success);
    await tick();
    assert.equal(requests.length,2);
    requests[1].reply({ok:true,sent:null,stopped:false});
    await done;
    assert.equal(requests.length,2);
    assert.match(ctx.msg,/取消结果未确认.*尚未确认机器狗停止/);
  }
  for (const nextRouteToken of [null,'','abc']) {
    const {ctx, requests, done} = await begin(file,[10,11,12]);
    requests[0].reply(success);
    await tick();
    requests[1].reply({...success,nextRouteToken});
    await done;
    assert.equal(requests.length,2);
    assert.match(ctx.msg,/有效确认凭据/);
    assert.equal(ctx.navCheckRequired,true);
  }
  {
    const {ctx, requests, done} = await begin(file,[10,11,12,13]);
    for (const nextRouteToken of ['abc','def','abc']) {
      requests.at(-1).reply({...success,nextRouteToken});
      await tick();
    }
    await done;
    assert.equal(requests.length,3);
    assert.match(ctx.msg,/有效确认凭据/);
  }
  for (const recovered of [true,false]) {
    const {ctx, requests, timers, done, emit} = await begin(file);
    ctx.notify(null, -Infinity);
    requests[0].reply(success);
    await tick();
    assert.equal(requests.length,1);
    assert.equal(timers[1].ms,100);
    if (!recovered) ctx.activeAction.poseDeadline = performance.now()-1;
    emit('arrival',1);
    timers[1].fn();
    await tick();
    if (recovered) {
      assert.equal(requests.length,2);
      requests[1].reply(success);
    } else {
      assert.equal(requests.length,1);
      assert.match(ctx.msg,/实时定位通信超时/);
    }
    await done;
  }
  {
    const {ctx, requests, timers, done} = await begin(file);
    timers[0].fn();
    await done;
    assert.equal(requests.length,1);
    assert.match(ctx.msg,/超时.*未自动重发请求.*尚未确认机器狗停止/);
    assert.equal(ctx.navCheckRequired,true);
  }
  for (const stopped of [true,false]) {
    const {ctx, requests, done} = await begin(file);
    requests[0].reply({ok:false,sent:null,stopped,checkRequired:true,
      error:'X30 报告规划路径有障碍，已请求取消导航'});
    await done;
    assert.match(ctx.msg,/X30 报告规划路径有障碍，电脑端已请求取消导航/);
    assert.equal(ctx.msg.includes('已确认导航空闲'),stopped);
    assert.equal(ctx.msg.includes('尚未确认机器狗停止'),!stopped);
    assert.equal(ctx.navCheckRequired,true);
    assert.equal(requests.length,1);
  }
  {
    const {ctx, requests, done} = await begin(file);
    requests[0].reply({ok:false,sent:null,stopped:true,checkRequired:true,
      error:'X30 原厂路径障碍反馈超时，电脑端已请求取消导航'});
    await done;
    assert.match(ctx.msg,/反馈超时，电脑端已请求取消导航/);
    assert.doesNotMatch(ctx.msg,/报告路径有障碍|电脑端电脑端/);
    assert.equal(requests.length,1);
  }
}

(async () => {
  for (const page of ['app.js','x30-1808/app.js']) await testPage(page);
  console.log('Offline navigation handoff tests passed on both map pages.');
})().catch(error => { console.error(error); process.exitCode=1; });
