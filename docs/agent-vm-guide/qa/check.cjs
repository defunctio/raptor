const {chromium}=require('playwright'), assert=require('node:assert/strict');
(async()=>{
 const browser=await chromium.launch({executablePath:'/usr/bin/chromium',args:['--no-sandbox','--disable-dev-shm-usage']});
 try{
 const page=await browser.newPage({viewport:{width:1360,height:900},reducedMotion:'reduce'});
 let errors=[];page.on('pageerror',e=>errors.push(String(e)));page.on('request',r=>{if(!r.url().startsWith('http://127.0.0.1:6798/')&&!r.url().startsWith('data:'))errors.push(r.url())});
 page.setDefaultTimeout(10000);
 await page.goto('http://127.0.0.1:6798/');
 const click=async s=>{await page.locator(s).first().click({timeout:10000})},shot=async name=>await page.screenshot({path:'qa/'+name+'.png',fullPage:true});
 await page.waitForSelector('#start');await click('.tag.l0');await page.waitForSelector('dialog[open]');await click('#sheet [data-layer]');assert.equal(await page.innerText('#sheetTitle'),'Linux VM');
 await page.keyboard.press('Escape');await click('#start');await page.waitForSelector('#play');await click('#play');
 assert.equal(await page.getAttribute('#play','aria-label'),'Play walkthrough');
 await click('#detail');await page.waitForSelector('.source');await click('.speed');assert.equal(await page.innerText('.speed'),'1.5×');
 await shot('tour');await page.keyboard.press('ArrowRight');await page.waitForSelector('[data-phase="1"]');
 await click('#detail');await click('[data-step="2"].stage');await shot('files');await click('[data-step="5"].stage');await shot('end');
 await click('.player a');await page.waitForSelector('#start');
 console.log('Walkthrough, 4-layer inspector, keyboard, history and speed OK');
 await click('a[href="#lab"]');await page.waitForSelector('#runLab');
 const tests=await page.evaluate(async()=>{
 const checked=[];
 for(let i=0;i<labs.length;i++){
 drawLab(i);
 const select=(n,v)=>{const el=document.querySelector('[data-choice="'+n+'"]');el.value=v;el.dispatchEvent(new Event('change',{bubbles:true}))};
 for(let a=0;a<labs[i].fields[0][1].length;a++){
 select(0,a);const count=document.querySelector('[data-choice="1"]')?.options.length||1;
 for(let b=0;b<count;b++){
 if(count>1) select(1,b);
 document.querySelector('#runLab').click();
 for(let n=0;n<200&&document.querySelector('#runLab').disabled;n++)await new Promise(r=>setTimeout(r,5));
 const title=document.querySelector('#result h3')?.textContent;
 if(!title||document.querySelectorAll('#log div').length!==3||title!==labs[i].decide([a,b])[0])throw new Error([i,a,b,title].join('/'));checked.push(title)
 }
 }
 }
 return checked;
 });
 console.log(tests.length,'simulations OK');
 const checks=await page.evaluate(()=>{
 drawGuide(1);
 for(let i=0;i<9;i++){document.querySelector('[data-frame="'+i+'"]').click();if(document.querySelectorAll('.bytes b').length!==9)throw Error('frame '+i)}
 drawGuide(3);document.querySelector('[data-os="1"]').click();const mac=document.querySelector('.command code').innerText.includes('aarch64');
 drawGuide(2);document.querySelector('[data-mode="1"]').click();const env=document.querySelector('#guideBody').innerText.includes('RAPTOR_CC_CREDENTIAL_MODE=env');
 drawGuide(4);const el=document.querySelector('#jobs');el.value=8;el.dispatchEvent(new Event('input'));const mem=document.querySelector('#estimate').innerText.includes('24 GiB');
 return [mac,env,mem]
 });assert.ok(checks.every(Boolean));console.log('Guides 9 examples OS, mode, capacity OK');
 await page.evaluate(()=>drawBuild());await shot('status');
 const overflows=[];
 for(const width of [320,390,768,820,1024,1280,1600]){
 await page.setViewportSize({width,height:835});
 const out=await page.evaluate(()=>{
 const tests=[];
 for(let p of ['overview','walkthrough/0','walkthrough/3','lab/0','lab/1','lab/2','lab/3','guides/0','guides/1','guides/2','guides/3','guides/4','status']){
 history.replaceState(null,'','#'+p);navigate();
 for(const el of document.querySelectorAll('a, button, select, p, h1, .bytes, .frameBox, .kicker, .facts, .command, dd, #result, .milestone, .guide')){
 const r=el.getBoundingClientRect();if(r.width&&(r.left< -1||r.right>innerWidth+1||el.clientWidth&&el.scrollWidth>el.clientWidth+3&&!el.matches('.stage,.tag,select,.status,.bar a,.out'))){tests.push([p,el.tagName,el.className,el.innerText.slice(0,22),Math.round(r.left),Math.round(r.right),el.scrollWidth-el.clientWidth])}
 }
 }
 return tests;
 });
 if(out.length)overflows.push([width,out.slice(0,10)])
 }
 console.log('Layout findings',JSON.stringify(overflows));console.log('Runtime or network errors',errors);assert.equal(errors.length,0)
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1})
