const {chromium}=require('playwright');
(async()=>{
 const browser=await chromium.launch({executablePath:'/usr/bin/chromium',args:['--no-sandbox','--disable-dev-shm-usage']});
 let [width,height,pageName,filename,reduced]=process.argv.slice(2);
 const page=await browser.newPage({viewport:{width:+width||1440,height:+height||960},reducedMotion:reduced?'reduce':'no-preference'});
 page.on('pageerror',e=>console.error(e));page.on('console',m=>{if(m.type()==='error')console.error(m.text())});
 await page.goto('http://127.0.0.1:6798/#'+(pageName||'overview'));await page.waitForTimeout(820);
 console.log(await page.evaluate(()=>[document.body.scrollWidth,document.body.scrollHeight,document.querySelector('h1')?.innerText]));
 await page.screenshot({path:'qa/'+(filename||'desktop')+'.png',fullPage:true});
 await browser.close()
})()
