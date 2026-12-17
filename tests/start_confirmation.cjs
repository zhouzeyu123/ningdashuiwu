'use strict';

// Offline Chromium only. Extract the UI up to (and excluding) the dispatch code.
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');
const { chromium } = require('playwright-core');
const source = file => fs.readFileSync(path.join(__dirname, '..', 'frontend', file), 'utf8');

async function test(browser, name) {
  const page = await browser.newPage({offline:true, serviceWorkers:'block'});
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  page.on('request', r => errors.push(r.url()));
  await page.setContent('<meta http-equiv="Content-Security-Policy" content="connect-src \'none\'">');
  await page.addStyleTag({content:source('nav_confirm.css')});
  await page.clock.install();
  await page.addScriptTag({content:source('nav_preflight.js')});
  const js = source(name);
  const i = js.indexOf('  async function startNavigation(');
  const j = js.indexOf('    const run = { navigating:', i);
  assert(i >= 0 && j > i && !js.slice(i,j).includes('postControl'));
  await page.addScriptTag({content:`
    const routeMode=true, pickerFloor={displayName:'110'}, modal={hidden:false},
      minClearanceM=null, pickerMapImage={}, selectedNavTarget=null,
      routeLoadError='', pickerPickingYaw=false, activeAction=null, waypointRequest=null;
    const routeChanged=()=>false, draftIssue=()=>'', pointsInOrder=()=>[{},{}],
      selectedRoute=()=>saved, saved={name:'test',waypointIds:[10,11]},
      targetSummary=()=>'P1', fmtTargetNumber=String;
    let pickerLoadId=1, fresh=true, last=performance.now(), escaped=false, accepted=0;
    const robotPose={posX:0,posY:0,posZ:0,electricity:60,chargeState:0};
    setInterval(()=>{if(fresh) last=performance.now();},300);
    window.addEventListener('keydown',e=>{ if(e.key==='Escape') escaped=true; });
    const routeIssue=()=>performance.now()-last>=5000?'定位过期':navPreflight.powerIssue(robotPose);
    ${js.slice(i,j)}
      accepted++;
    }
  `});
  const open = () => page.evaluate(()=>{ window.result = startNavigation(saved); });
  const end = () => page.evaluate(async()=>{ await window.result; return accepted; });
  const button = page.getByRole('button',{name:'确认并启动导航'});
  await open();
  const prompt = await page.locator('dialog.nav-confirm p').textContent();
  assert.match(prompt,/原厂停障不保证绕行/);
  assert.match(prompt,/至少 2 米/);
  assert.match(prompt,/路径|全程/);
  await page.clock.runFor(6500);
  assert.equal(await button.isEnabled(),true);
  await button.click();
  assert.equal(await end(),1);
  await open();
  await page.keyboard.press('Escape');
  assert.equal(await end(),1);
  assert.equal(await page.evaluate(()=>escaped),false);
  await open();
  await page.evaluate(()=>{robotPose.chargeState=1;});
  await page.clock.runFor(300);
  assert.equal(await button.isDisabled(),true);
  await page.getByText('取消',{exact:true}).click();
  assert.equal(await end(),1);
  await page.evaluate(()=>{robotPose.chargeState=0;});
  await open();
  await page.evaluate(()=>{pickerLoadId++;});
  await page.clock.runFor(300);
  assert.equal(await button.isDisabled(),true);
  await page.keyboard.press('Escape');
  assert.equal(await end(),1);
  await open();
  await page.evaluate(()=>{fresh=false;});
  await page.clock.runFor(6000);
  assert.equal(await button.isDisabled(),true);
  await page.keyboard.press('Escape');
  assert.equal(await end(),1);
  assert.deepEqual(errors,[]);
  await page.close();
  console.log('PASS', name, 'slow confirmation, cancellation, charger, map change and stale pose');
}

(async()=>{
  const chrome='C:/Program Files/Google/Chrome/Application/chrome.exe';
  const browser=await chromium.launch({headless:true,executablePath:process.env.CHROME_PATH ||
    (fs.existsSync(chrome)?chrome:undefined)});
  try { for(const name of ['app.js','x30-1808/app.js']) await test(browser,name); }
  finally { await browser.close(); }
})().catch(e=>{console.error(e); process.exitCode=1;});
