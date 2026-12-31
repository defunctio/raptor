// Offline browser contract. Synthetic frames live only in this test and are
// never served by the dashboard. Run with Node and Playwright from the checkout.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require('playwright');
const origin = 'http://127.0.0.1:6798';
const view = 'v'.repeat(43);
const resources = {
  '/': ['index.html','text/html'], '/dashboard.css': ['dashboard.css','text/css'],
  '/dashboard.js': ['dashboard.js','text/javascript'], '/mark.svg': ['mark.svg','image/svg+xml']
};
const stamp = Date.parse('2026-01-20T10:35:00Z');
const stages = ['admission','queued','booting','transfer','running','cleanup','settling'];
function job(id, phase, extras = {}) {
  const last = phase === 'stopped' ? stages.length : stages.indexOf(phase);
  const times = [75, 2530, 1640, 721, 36101, 112, 531];
  const durations_ms = Object.fromEntries(stages.map((name,i) => [name,i <= last ? times[i] : 0]));
  return {
    id: id.padEnd(16,'0'), phase, accelerator: 'kvm', updated_ms: stamp - 2300,
    durations_ms, elapsed_ms: Object.values(durations_ms).reduce((a,b) => a+b),
    vcpus: 2, guest_mib: 3072, slot_limit: 3, input_bytes: last >= 3 ? 26410807 : 0,
    output_bytes: last >= 4 ? 40400 : 0, exit_reason: phase === 'stopped' ? 'completed' : null,
    cleanup: last > 5 ? 'reaped' : last < 2 ? 'not_started' : 'unconfirmed',
    requests: null, usd: null, settlement: 'unavailable', booking_missing: false, stale: false,
    ...extras
  };
}
const jobs = [
  job('7d28be','running', {elapsed_ms: 118000, durations_ms: {
    admission: 80, queued: 2060, booting: 1640, transfer: 2045, running: 112175, cleanup: 0, settling: 0
  }}),
  job('5c12f4','booting'), job('8c962a','queued'), job('b122d4','settling'),
  job('cca032','stopped',{requests: 9, usd: 0.1563, settlement: 'pending'}),
  job('155f5a','stopped',{requests: 3, usd: 0.04, settlement: 'settled', exit_reason: 'cancelled'}),
  job('feb323','stopped',{requests: 25, usd: 1.13, settlement: 'settled'}),
  job('3fab88','stopped',{requests: 7, usd: 0.0725, settlement: 'settled'}),
];
const sample = {schema: 1, state: 'ok', skipped: 0, jobs, now_ms: stamp};
const shotDir = process.env.VM_DASHBOARD_SHOTS;
async function capture(page, name) {
  if (shotDir) await page.screenshot({path: path.join(shotDir, name + '.png'), fullPage: true});
}

async function run() {
  const browser = await chromium.launch({executablePath: process.env.CHROMIUM_BIN || '/usr/bin/chromium',
    args: ['--disable-dev-shm-usage']});
  try {
    const page = await browser.newPage({viewport:{width:1360,height:900}, reducedMotion:'reduce', locale:'en-US'});
    page.setDefaultTimeout(7000);
    const problems = [];
    page.on('pageerror', err => problems.push(err.message));
    let mode = 'live', data = sample, polls = 0;
    await page.context().setOffline(true);
    await page.route('**/*', async route => {
      const request = route.request();
      const url = new URL(request.url());
      assert.equal(url.origin, origin);
      assert.equal(url.search + url.hash, '');
      assert.equal(request.method(), 'GET');
      if (url.pathname === '/v1/activity') {
        polls++;
        assert.equal(request.headers()['x-vm-view'], view);
        assert.equal(request.headers()['cookie'], undefined);
        if (mode === 'disconnected') return route.abort();
        if (mode === 'expired') return route.fulfill({status: 403, body:''});
        return route.fulfill({json:data});
      }
      assert.equal(request.headers()['x-vm-view'], undefined);
      const [file,contentType] = resources[url.pathname];
      return route.fulfill({contentType,body:fs.readFileSync(path.join(__dirname,file))});
    });
    const text = selector => page.locator(selector).innerText();
    const expect = async (selector, value) => page.waitForFunction(
      ([s,part]) => document.querySelector(s)?.innerText.includes(part), [selector,value]);
    const refresh = async () => {
      const done = page.waitForResponse(response => response.url().endsWith('/v1/activity'));
      await page.locator('#refresh').click();
      await done;
    };
    await page.goto(origin + '/');
    await expect('#empty-title','Private link required');
    assert.equal(polls,0);
    await page.goto('about:blank');
    await page.goto(origin + '/#' + view);
    await expect('#connection','Live');
    assert.equal(page.url(),origin + '/');
    assert.equal(await text('#active'),'2');
    assert.equal(await text('#cpus'),'4 vCPU');
    assert.equal(await text('#memory'),'6 GiB guest RAM');
    assert.equal(await text('#total'),'≥ $1.3988');
    assert.equal(await page.locator('.row').count(),8);
    assert.equal(await text('#requests'),'—');
    assert.match(await text('#inbound'),/MiB\/s/);
    assert.equal(await page.evaluate(() => getComputedStyle(document.querySelector('.fill')).transitionDuration),'0s');
    for (const width of [1600,1360,1180,1024,971,960,768,600,490,390,360,320]) {
      await page.setViewportSize({width,height:900});
      const issues = await page.evaluate(() => {
        const errors = [];
        if (document.documentElement.scrollWidth > innerWidth) errors.push('page');
        for (const node of document.querySelectorAll('.stat,.columns,.columns > *,#timeline li,.facts div,.value,code,.chip')) {
          if (node.clientWidth && node.scrollWidth > node.clientWidth + 1) errors.push(node.className || node.tagName);
        }
        return errors;
      });
      assert.deepEqual(issues,[], 'layout at ' + width + ': ' + issues);
      if ([1360,971,390,320].includes(width)) await capture(page,'activity-' + width);
    }
    await page.getByRole('button',{name:'Queued', exact:true}).click();
    assert.equal(await page.locator('.row').count(),1);
    assert.equal(await text('#active'),'2');
    await page.locator('.row').click();
    assert.equal(await page.evaluate(() => document.activeElement.id),'detail');
    await page.locator('#back').click();
    assert.equal(await page.evaluate(() => document.activeElement.dataset.id),jobs[2].id);
    await page.setViewportSize({width:1360,height:900});
    await page.locator('[data-filter="all"]').click();
    await page.locator('.row').first().focus();
    await page.keyboard.press('ArrowDown');
    assert.equal(await text('#phase'),'Booting');
    await page.keyboard.press('End');
    assert.equal(await text('#guest'),'VM 3FAB88');
    await page.keyboard.press('Home');
    await page.keyboard.press('Enter');
    assert.equal(await text('#guest'),'VM 7D28BE');
    await page.locator('[data-filter="attention"]').click();
    assert.equal(await page.locator('.row').count(),2);
    await page.locator('.row').first().click();
    assert.equal(await text('#cost'),'≥ $0.1563');
    await page.locator('[data-filter="all"]').click();
    data = structuredClone(sample);
    Object.assign(data.jobs[4], {usd:0.5, settlement:'settled'});
    await refresh();
    await expect('#cost','$0.5000');
    assert.equal(await text('#settlement'),'Settled');
    assert.equal(await text('#total'),'≥ $1.7425');
    assert.equal(await page.locator('.row').count(),8);
    data.jobs[1].stale = true;
    await refresh();
    await expect('#connection','Check feed');
    assert.equal(await text('#active'),'1');
    await expect('#notice','lost contact');
    await capture(page,'stale');
    await page.locator('#pause').click();
    await expect('#connection','Paused');
    const frozen = polls;
    await page.waitForTimeout(1750);
    assert.equal(polls,frozen);
    mode = 'disconnected';
    await page.locator('#pause').click();
    await expect('#connection','Offline');
    assert.equal(await page.locator('.row').count(),8);
    await expect('#notice','last sample');
    mode = 'live';
    data = sample;
    await expect('#connection','Live');
    assert.equal(await text('#active'),'2');
    data = {...sample, state:'missing', jobs:[]};
    await refresh();
    await expect('#empty-title','No activity yet');
    assert.equal(await page.locator('.row').count(),0);
    assert.equal(await text('#active'),'—');
    await capture(page,'empty');
    data = {...sample, skipped:2, jobs:[]};
    await refresh();
    await expect('#empty-title','Activity unavailable');
    await expect('#notice','omitted');
    mode = 'expired';
    await refresh();
    await expect('#connection','Offline');
    assert.equal(await page.locator('#refresh').isDisabled(),true);
    assert.deepEqual(problems,[]);
    console.log('CHECK 12 widths, keyboard and focus, reduced motion, filters, late settlement, stale jobs, pause, reconnect and missing data passed');
  } finally {
    await browser.close();
  }
}
run().catch(error => { console.error(error); process.exitCode = 1; });
