const {chromium}=require('playwright'), assert=require('node:assert/strict');
(async()=>{
 const browser=await chromium.launch({executablePath:'/usr/bin/chromium',args:['--no-sandbox','--disable-dev-shm-usage']});
 try{
 const p=await browser.newPage({viewport:{width:1080,height:750}});
 const errors=[];p.on('pageerror',e=>errors.push(String(e)));
 await require('./offline.cjs')(p,errors);
 await p.evaluate(()=>{window.events=[];new MutationObserver(()=>events.push(document.querySelector('#scene').dataset.phase)).observe(document.querySelector('#scene'),{attributeFilter:['data-phase']});document.getElementById('start').click();speed=2});
 await p.waitForFunction(()=>document.querySelector('[aria-label="Replay walkthrough"]'),null,{timeout:110000});
 const events=await p.evaluate(()=>window.events);
 console.log('Auto chapter sequence',events);
 assert.deepEqual(events,['0','1','2','3','4','5']);
 await p.locator('#play').click();
 await p.waitForSelector('[data-phase="0"]');await p.locator('#motion').click();
 await p.waitForSelector('.still #play[aria-label="Play walkthrough"]');
 await p.setViewportSize({width:390,height:844});await p.locator('#menu').click();
 await p.locator('nav a[href="#lab"]').click();await p.waitForSelector('#runLab');await p.locator('select').selectOption('2');await p.locator('#runLab').click();
 await p.waitForSelector('#result h3');assert.equal(await p.innerText('#result h3'),'Entry skipped');
 await p.locator('a.status').click();await p.waitForSelector('.buildView');assert.equal(await p.getAttribute('a.status','aria-current'),'page');
 await p.locator('.brand').click();await p.waitForSelector('#start');
 for(let i=0;i<4;i++){await p.locator('.tag.l'+i).click();await p.waitForSelector('#sheetTitle');console.log(await p.innerText('#sheetTitle'));await p.locator('#closeSheet').click()}
 assert.equal(errors.length,0);console.log('Replay, mobile nav, scenarios and inspector passed')
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1})
