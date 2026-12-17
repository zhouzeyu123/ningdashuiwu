'use strict';
// Run with node tests/start_feedback.cjs. All HTTP operations are intercepted.
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');
const vm = require('node:vm');
const source = file => fs.readFileSync(path.join(__dirname, '..', 'frontend', file), 'utf8');
const pending = { stopped:true, rechecking:true, perceptionReady:false, obstacle:null,
  reason:'机身附近有低回波，尚未连续确认净空', isolatedBodyXYZ:[.50,-.18,-.372] };
const clear = { stopped:true, perceptionReady:true, obstacle:false, reason:'', message:'复核通过' };
const replies = [];
const requests = [];
const mock = async (url, init) => {
  requests.push([url, init.method]);
  assert.ok(replies.length, 'unexpected request');
  const status = replies[0].httpStatus || 200;
  return {ok:status < 400, status, json:async () => replies.shift()};
};
const context = vm.createContext({
  window:{}, fetch:mock, setTimeout, clearTimeout, AbortController
});
vm.runInContext(source('nav_preflight.js'), context);
const api = context.window.navPreflight;
const factory = {...clear, preflightVersion:'20261216-1', continuousCheck:true, safetySource:'x30',
  brakeMode:1,velocitySource:2,stopTime:1,pathObstacle:false};
assert.match(api.policyLabel(factory), /X30 原厂停避障/);
assert.equal(api.factoryFeedback({...factory,message:'X30 原厂停障模式'}).message,'X30 原厂停障模式');
assert.equal(api.factoryFeedback({...factory,stopped:false,perceptionReady:false,message:'本机仍有控制任务'}).issue,
  '本机仍有控制任务');
assert.match(api.policyLabel({preflightVersion:'20261215-3'}), /旧后台.*重启/);
assert.match(api.policyLabel({preflightVersion:'20261215-4'}), /实时距离仅提示/);
assert.equal(api.policyLabel({}), '');
function testMapBattery(file) {
  const script = source(file);
  const begin = script.indexOf('  function routeIssue(');
  const end = script.indexOf('  function updateNavTargetPanel(', begin);
  assert.ok(begin >= 0 && end > begin);
  const validate = vm.runInNewContext(`((robotPose, count) => {
    const checkingNav = false, navCheckRequired = false, pickerFloor = {requireGrid:true};
    const heightEdited = () => false, liveIssue = () => '', clearanceMessage = () => '',
      pointInsideFloor = () => true;
    ${script.slice(begin,end)}
    return routeIssue(Array.from({length:count}, () => ({posZ:0, angleYaw:0})));
  })`, {window:{navPreflight:api}});
  for (const count of [1,2]) {
    const pose = {navigationMinBattery:10, posZ:0, chargeState:0, onDockState:0};
    for (const electricity of [10, 19, 20]) assert.equal(validate({...pose,electricity},count), '');
    assert.match(validate({...pose,electricity:9},count), /低于 10%/);
    for (const electricity of [null, undefined, -1, NaN, 101])
      assert.match(validate({...pose,electricity},count), /有效电量/);
    for (const navigationMinBattery of [20, 8, undefined])
      assert.match(validate({...pose,electricity:19,navigationMinBattery},count), /低于 20%/);
    assert.match(validate({...pose,electricity:19,chargeState:1},count), /充电中/);
    assert.match(api.batteryNotice({...pose,electricity:19}), /低于 10%/);
  }
}
async function testTargetReadout(file) {
  // Real 110 stop coordinates and the recorded voxel. Keep all requests in memory.
  const ids = [10,11];
  const p1 = {id:10,posX:-.477308,posY:.031560,obstacleX:0,obstacleY:.4,nearestM:.602969,hits:10};
  const p2 = {id:11,posX:.422921,posY:.050713,obstacleX:0,obstacleY:.4,nearestM:.54851,hits:10};
  const hits = {frames:113,points:[p1,p2]};
  const clean = {frames:10,points:ids.map(id=>({id,hits:0}))};
  const text = api.describeStops(hits, ids, id=>'P'+(id-9));
  assert.match(text,/P1 10\/113.*右上方.*0\.603 米.*P2 10\/113.*0\.549 米/);
  assert.equal(api.stopMarkers(hits,ids).length,1);
  assert.equal(api.stopMarkers(hits,[11,10]).length,0);
  const script = source(file);
  const begin = script.indexOf(file==='app.js' ? '  function checkTargetQuery(' : '  async function checkNavigation(');
  const end = script.indexOf('  function cancelNavigation()',begin);
  assert.ok(begin>0 && end>begin);
  const check = vm.runInNewContext(`(async (robotPose = null, routeMode = true) => {
    const selectedRouteId = 1, draftIds = [10,11],
      pickerFloor = {floorId:'110'}, modal = {hidden:false}, waypoints = [{id:10},{id:11}],
      pickerLoadId = 1, selectedNavTarget = {posX:0,posY:1}, routeLoadError = '', MapView = null,
      pointInsideFloor = () => true,
      selectedRoute = () => ({}), navigationMapId = () => 0, draftIssue = () => '',
      routeChanged = () => false, liveIssue = () => '', updateNavTargetPanel = () => {},
      updateRobotMapLabel = () => {}, renderPickerMap = () => {}, setPickerStatus = text=>{msg=text;};
    let checkingNav=false, activeAction=null, navCheckRequired=true, navCheckHint, checkMarker,
      stopChecks, msg, controllerLabel, perceptionIssue;
    ${script.slice(begin,end)}
    await checkNavigation();
    return {msg, navCheckRequired, stopChecks, checkMarker};
  })`, {window:{navPreflight:api},fetch:mock,URLSearchParams,AbortController,setTimeout,clearTimeout,performance});
  const current = {...clear, preflightVersion:'20261215-4', continuousCheck:true, warning:'周边测点'};
  for (const targetCheck of [hits,clean,undefined,{error:'采样失败'},{frames:3,points:clean.points.slice().reverse()}]) {
    requests.length = 0;
    replies.push({...current, targetCheck});
    const result = await check();
    assert.equal(result.navCheckRequired, false, file+' '+result.msg);
    if (targetCheck===hits) assert.match(result.msg, /仅提示.*P1.*0\.603 米/);
    if (file!=='app.js' && targetCheck===hits) assert.equal(result.stopChecks.points.length,1);
    assert.deepEqual(requests, [['/api/nav/status?floorId=110&mapId=0&routeId=1','GET']]);
  }
  for (const issue of [{obstacle:true,reason:'机身轮廓被占用'}, {reason:'路径报警'}, {perceptionReady:false},
      {stopped:false}, {stopped:undefined}, {ok:false}, {error:'采样中断'}, {obstacle:null}, {powerIssue:true},
      {preflightVersion:'20261215-3',stationaryLowOnly:true}]) {
    requests.length = 0;
    replies.push({...current, targetCheck:hits, ...issue});
    assert.equal((await check()).navCheckRequired,true);
    assert.deepEqual(requests, [['/api/nav/status?floorId=110&mapId=0&routeId=1','GET']]);
  }
  const pose = {preflightVersion:factory.preflightVersion};
  for (const route of [true,false]) {
    for (const brakeMode of [1,2]) {
      requests.length = 0;
      // No targetCheck and no bodyFrames. Old display fields in a mixed reply are ignored.
      replies.push({...factory, brakeMode, targetCheck:brakeMode===1?undefined:hits, nearestM:.38});
      const result = await check(pose,route);
      assert.equal(result.navCheckRequired,false,file+' '+result.msg);
      assert.match(result.msg,brakeMode===1 ? /X30 原厂停障/ : /X30 原厂避障/);
      assert.doesNotMatch(result.msg,/测点|采样|最近距离|0\.603|未核实/);
      assert.ok(!result.stopChecks && !result.checkMarker);
      const suffix=route?'routeId=1':'posX=0&posY=1';
      assert.deepEqual(requests,[['/api/nav/status?floorId=110&mapId=0&'+suffix,'GET']]);
    }
  }
  for (const issue of [{safetySource:undefined},{safetySource:'local'},{preflightVersion:undefined},
      {brakeMode:0},{brakeMode:'1'},{brakeMode:undefined},{velocitySource:1},{velocitySource:null},
      {stopTime:0},{stopTime:null},{stopTime:-1},{stopTime:Infinity},{stopTime:NaN},{stopTime:'1'},
      {pathObstacle:true},{pathObstacle:null},{pathObstacle:undefined},{obstacle:true},{obstacle:null},
      {reason:'停避障反馈中断'},{perceptionReady:false},{continuousCheck:false},{stopped:false},
      {chargeState:1},{onDockState:1},{powerIssue:true},{error:'通信错误'},{ok:false}]) {
    requests.length=0;
    const data = {...factory,...issue};
    replies.push(data);
    assert.equal(api.clear(data),false,JSON.stringify(issue));
    const result=await check(pose);
    assert.equal(result.navCheckRequired,true,file+' '+JSON.stringify(issue));
    assert.doesNotMatch(result.msg,/复核通过/);
    assert.deepEqual(requests,[['/api/nav/status?floorId=110&mapId=0&routeId=1','GET']]);
  }
  // A response from the old backend cannot clear a failed check on the new one, or vice versa.
  replies.push(current,factory);
  assert.equal((await check(pose)).navCheckRequired,true);
  assert.equal((await check({preflightVersion:current.preflightVersion})).navCheckRequired,true);
}
async function testRouteInterruption(file) {
  const script = source(file);
  const posted = [];
  const intercept = (url,init) => {
    posted.push(JSON.parse(init.body));
    return mock(url,init);
  };
  const handler = script.slice(script.indexOf('  async function postControl('), script.indexOf('  function controlTarget('));
  const start = script.slice(script.indexOf('  async function startNavigation('), script.indexOf('  // ---------- 事件（与系统B一致）', script.indexOf('  async function startNavigation(')));
  const execute = vm.runInNewContext(`(async () => {
    const routeMode = true, pickerFloor = {displayName:'110'}, modal = {hidden:false},
      pickerMapImage = {}, selectedNavTarget = null, routeLoadError = '', pickerPickingYaw = false,
      waypointRequest = null, pickerLoadId = 1, robotPose = {posX:0,posY:0,posZ:0}, minClearanceM=null,
      routeUI = {steps:{}, status:{scrollIntoView(){}}}, navProgress = {}, waypoints = [{id:10},{id:11}];
    const saved = {id:3,name:'test',waypointIds:[11,10]}, selectedRoute = () => saved,
      pointsInOrder = ids => ids.map(id => ({id})), routeChanged = () => false, draftIssue = () => '',
      routeIssue = () => '', pointLabel = () => 'P2', targetSummary = () => 'P2', fmtTargetNumber = String,
      renderPickerMap = () => {}, controlTarget = () => ({}), checkNavigation = async text => {recheck = text;};
    let activeAction = null, navCheckRequired = false, navCheckHint, message, recheck;
    const setActiveAction = obj => {activeAction = obj;}, setPickerStatus = text => {message = text;};
    ${handler}
    ${start}
    await startNavigation(saved);
    return {message, navCheckRequired, recheck};
  })`, {window:{navPreflight:{...api, confirmStart:async () => true}}, fetch:intercept, setTimeout, clearTimeout, AbortController});
  const target = '目标点的机身转向范围内检测到障碍点（0.603 米）';
  for (const stopped of [true, false, undefined, 'true']) {
    const status = stopped === true ? '导航空闲且速度接近零，请现场复核' : '未确认停稳，请立即核对现场';
    requests.length = 0;
    replies.push({httpStatus:502, ok:false, sent:null, arrived:false, stopped, checkRequired:true,
      error:target + '，已请求取消导航。' + status});
    const result = await execute();
    assert.equal(result.navCheckRequired, true);
    assert.match(result.message, /第 1 步 P2.*0\.603 米.*已请求取消导航.*0\/2 点.*不再下发/);
    if (file === 'x30-1808/app.js') assert.match(result.message, /距目标点 0\.603 米/);
    assert.ok(result.message.includes(status));
    assert.doesNotMatch(result.message, /未发送/);
    assert.equal(result.message.includes('尚未确认机器狗停止'), stopped !== true);
    assert.equal(result.recheck, undefined);
    assert.deepEqual(requests, [['/api/nav/point','POST']]);
  }
  replies.push({httpStatus:409, ok:false, sent:false, checkRequired:true, error:target});
  const rejected = await execute();
  assert.match(rejected.message, /本次目标未发送/);
  assert.equal(rejected.recheck, undefined);
  assert.doesNotMatch(rejected.message, /已请求取消导航|尚未确认机器狗停止/);
  requests.length=0;
  replies.push({ok:false,sent:null,checkRequired:true,stopped:true,error:'X30 报告规划路径近段有障碍，已请求取消导航'});
  const alarm=await execute();
  assert.match(alarm.message,/X30 报告规划路径近段有障碍.*0\/2 点.*不再下发/);
  assert.equal(alarm.navCheckRequired,true);
  assert.equal(alarm.recheck,undefined);
  assert.deepEqual(requests,[['/api/nav/point','POST']]);
  assert.equal(posted.length,6);
  for (const p of posted) {
    assert.deepEqual([p.ObsMode,p.NavMode,p.Speed,p.verifyArrival,p.routeIndex],[0,1,1,true,0]);
  }
  assert.equal(replies.length, 0);
}
async function run() {
  for (const legacy of [true,false]) {
    const low = legacy ? pending : {...pending, reason:'右前方有低位测点', stationaryLowOnly:true};
    for (const latest of [clear, low, {...clear,obstacle:true}, {...clear,stopped:false}, {}]) {
      requests.length = 0;
      replies.push(low,latest);
      const result = await api.check('?routeId=3', new AbortController().signal, ()=>true, ()=>{});
      assert.equal(api.clear(result),latest===clear);
      assert.equal(replies.length,0);
      assert.deepEqual(requests,Array(2).fill(['/api/nav/status?routeId=3','GET']));
    }
  }
  for (const state of [{...pending,obstacle:true}, {...pending,stopped:false}, {...pending,targetPending:true},
      {...pending,targetCheck:{points:[{hits:1}]}}, {...pending,reason:'机身附近有低回波，尚未连续确认净空。路径障碍'}]) {
    replies.push(state);
    const result = await api.check('', new AbortController().signal, ()=>true, ()=>assert.fail('unexpected recheck'));
    assert.equal(api.clear(result),false);
  }
  assert.match(api.describeLow(pending),/向前50 厘米、向右18 厘米/);
  const low = {...pending, continuousCheck:true, stationaryLowOnly:true,
    bodyFrames:48, lowFrames:41, frequentLowXY:[.50,.22], frequentLowFrames:9};
  assert.match(api.describeLow(low),/48 帧，41 帧.*向前50 厘米、向左22 厘米.*9 帧/);
  for (const status of [low, {...clear,chargeState:1}, {...clear,onDockState:1},
                        {...pending,powerIssue:true}, {...clear,chargeState:2}]) {
    requests.length = 0;
    replies.push(status);
    const result = await api.check('', new AbortController().signal, ()=>true, ()=>assert.fail('duplicate'));
    assert.equal(api.clear(result),false);
    assert.deepEqual(requests,[['/api/nav/status','GET']]);
  }
  assert.match(api.powerIssue({chargeState:1}), /充电中/);
  assert.equal(api.powerIssue({chargeState:0,onDockState:0}), '');
  const stops = {frames:51,points:[{id:10,hits:0},{id:11,hits:51}]};
  const label = id => 'P' + (id-9);
  assert.match(api.describeStops(stops, [10,11], label), /P1 0\/51，P2 51\/51/);
  assert.match(api.describeStops(stops, [11,10], label), /路线已变更/);
  for (const file of ['app.js','x30-1808/app.js']) {
    testMapBattery(file);
    await testTargetReadout(file);
    await testRouteInterruption(file);
    // Exercise the real dispatch response handler with only fake data.
    const script = source(file);
    const handler = script.slice(script.indexOf('  async function postControl('),script.indexOf('  function controlTarget('));
    const post = vm.runInContext('(() => { let navCheckHint, navCheckRequired;'+handler+';return postControl;})()',context);
    for (const sent of [false, true, null, undefined]) {
      requests.length=0;
      replies.push({ok:false,sent,error:pending.reason,checkRequired:true});
      await assert.rejects(()=>post('/api/nav/point',{},1500), err => Boolean(err.recheckStart)===(sent===false));
      assert.deepEqual(requests,[['/api/nav/point','POST']]);
      assert.equal(replies.length,0);
    }
  }
  console.log('Both map pages passed offline X30/legacy feedback, protected dispatch and cancellation checks.');
}
run().catch(e=>{ console.error(e); process.exitCode=1; });
