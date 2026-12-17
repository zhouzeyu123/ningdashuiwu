'use strict';

// Run with node tests/teleop_controls.cjs and playwright-core on NODE_PATH.
// Only the control card and its handler are loaded into a blank, offline page.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright-core');

const front = name => fs.readFileSync(path.join(__dirname, '..', 'frontend', name), 'utf8');
const controls = front('index.html').match(/<section\b[^>]*\bteleop-card\b[^>]*>[\s\S]*?<\/section>/);
const handlers = front('app.js').match(/const teleopStatus = [\s\S]*?\nsetupTeleopControls\(\);/);
assert(controls && handlers, 'Could not find teleop controls or setup code');

async function run(browser) {
  const page = await browser.newPage({offline: true, serviceWorkers: 'block'});
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.route('**/*', route => {
    errors.push('Unexpected network request ' + route.request().url());
    return route.abort();
  });
  await page.setContent('<meta http-equiv="Content-Security-Policy" content="connect-src \'none\'">' + controls[0]);
  const now = Date.UTC(2026, 0, 1);
  await page.clock.install({time: new Date(now)});
  await page.clock.pauseAt(new Date(now + 10000));
  await page.evaluate(() => {
    window.inspectionAccess = {read_only: false};
    window.isBusy = false;
    window.calls = [];
    window.unexpected = [];
    window.fetch = async (url, init) => {
      if (url !== '/api/robot/teleop' || init.method !== 'POST') {
        unexpected.push(url);
        throw Error('Unexpected request');
      }
      const {Command, Value, dryRun} = JSON.parse(init.body);
      calls.push([Command, Value, dryRun]);
      const mode = window.nextResponse;
      window.nextResponse = null;
      if (mode === 'pending') {
        await new Promise((resolve, reject) => {
          window.reply = resolve;
          init.signal.addEventListener('abort', () => reject(Error('timeout')), {once: true});
        });
      }
      const ok = mode !== 'reject';
      const data = {ok, sent: true, dryRun: false, teleopResult: {ok, errorCode: ok ? 0 : 17}};
      return {ok: true, json: async () => data};
    };
  });
  await page.addScriptTag({content: handlers[0]});

  const button = id => page.locator('[data-command="' + id + '"]');
  const reset = mode => page.evaluate(m => { calls.length = 0; window.nextResponse = m; }, mode);
  const expect = async (...commands) => {
    const values = {1: .5, 2: .5, 3: .35, 4: .35, 11: .1, 12: .1};
    assert.deepEqual(await page.evaluate(() => calls), commands.map(id => [id, values[id] ?? -1, false]));
  };
  const press = async (id, mouseButton = 'left') => {
    const {x, y, width, height} = await button(id).boundingBox();
    await page.mouse.move(x + width / 2, y + height / 2);
    await page.mouse.down({button: mouseButton});
  };
  const tick = ms => page.clock.runFor(ms);
  const tap = id => button(id).evaluate(node => node.click());
  const status = () => page.locator('#teleopStatus').textContent();

  for (const [id, label] of [[16,'站立'],[18,'开始运动'],[15,'趴下'],[6,'速度清零'],[14,'停止运动'],[13,'软急停']]) {
    await reset();
    assert((await button(id).textContent()).includes(label));
    await press(id);
    await page.mouse.up();
    await tick(600);
    await expect(id);
  }
  for (const [id, label] of [[1,'前进'],[2,'后退'],[3,'左转'],[4,'右转'],[11,'左移'],[12,'右移']]) {
    await reset();
    assert.equal((await button(id).textContent()).trim(), label);
    await press(id);
    await expect(id);
    await tick(260);
    await expect(id, id);
    await page.mouse.move(0, 0);
    await page.mouse.up();
    await tick(800);
    await expect(id, id, 6);
  }
  console.log('PASS single commands, all six holds and release outside button');

  await reset();
  await press(1, 'right');
  await page.mouse.up({button: 'right'});
  await expect();
  await button(3).focus();
  await page.keyboard.down('Space');
  await page.keyboard.down('Space');
  await expect(3);
  await tick(260);
  await page.keyboard.up('Space');
  await tick(800);
  await expect(3, 3, 6);
  console.log('PASS right-click ignored, keyboard hold and release');

  await reset();
  await press(1);
  await page.evaluate(() => { window.nextResponse = 'pending'; });
  await tick(850);
  await expect(1, 1); // A slow repeat must not allow further concurrent commands.
  await page.mouse.up();
  await expect(1, 1, 6);
  await page.evaluate(() => reply());
  await tick(800);
  await expect(1, 1, 6);
  assert.match(await status(), /清零/);

  for (const stop of [13, 14, 6, 'hidden', 'blur', 'pagehide', 'pointercancel']) {
    await reset('pending');
    await press(2);
    if (typeof stop === 'number') await tap(stop);
    else await page.evaluate(kind => {
      if (kind === 'hidden') {
        Object.defineProperty(document, 'hidden', {configurable: true, value: true});
        document.dispatchEvent(new Event('visibilitychange'));
        delete document.hidden;
      } else if (kind === 'pointercancel') {
        window.dispatchEvent(new PointerEvent('pointercancel', {pointerId: 1}));
      } else window.dispatchEvent(new Event(kind));
    }, stop);
    const end = typeof stop === 'number' ? stop : 6;
    await expect(2, end);
    await page.evaluate(() => reply());
    await tick(600);
    await page.mouse.up();
    await tick(600);
    await expect(2, end);
    assert.equal(await page.locator('.holding').count(), 0);
    if (stop === 13) assert.match(await status(), /软急停/);
  }
  console.log('PASS no queued movement or late repeats after stop, cancel or focus loss');

  for (const mode of ['reject', 'pending']) {
    await reset(mode);
    await press(12);
    await tick(2000);
    await expect(12, 6);
    await page.mouse.up();
    await expect(12, 6);
    assert.match(await status(), mode === 'reject' ? /17/ : /超时/);
  }
  assert.deepEqual(await page.evaluate(() => unexpected), []);
  assert.deepEqual(errors, []);
  console.log('PASS failures and timeouts stop repeats, no network access');
}

(async () => {
  const chrome = 'C:/Program Files/Google/Chrome/Application/chrome.exe';
  const executablePath = process.env.CHROME_PATH || (fs.existsSync(chrome) ? chrome : undefined);
  const browser = await chromium.launch({headless: true, executablePath});
  try { await run(browser); }
  finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
