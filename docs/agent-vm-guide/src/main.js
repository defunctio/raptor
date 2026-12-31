const $=s=>document.querySelector(s), all=s=>[...document.querySelectorAll(s)];
const ico=(name,size=20,fill=false)=>`<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="${fill?'currentColor':'none'}" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" focusable="false" aria-hidden="true">${icons[name]}</svg>`;
const github='https://github.com/defunctio/raptor', revision=runtime.revision, limitsInfo=runtime.limits;
const out=(url,name)=>`<a class="out" href="${url}" target="_blank" rel="noopener noreferrer">${name} ${ico('ArrowUpRight',15)}</a>`;
const pad=n=>('0'+n).slice(-2);
const safe=s=>s.replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;');
const chips=(rows)=>`<div class="facts">${rows.map(([k,v])=>`<div><dt>${k}</dt><dd>${v}</dd></div>`).join('')}</div>`;
let route='',stopMotion=matchMedia('(prefers-reduced-motion: reduce)').matches,tourIndex=0,playing=false,elapsed=0,tech=false,lastFrame=0,labRun=0;
function toast(text){
 $('#toast').textContent=text;$('#toast').classList.add('show');
 clearTimeout(toast.timer);toast.timer=setTimeout(()=>$('#toast').classList.remove('show'),1900)
}
const inspect=[
 ['Bot','Delegated agent','A tool-using Claude Code process runs as an ordinary user inside this one guest. RAPTOR limits its tools and gives it a private home and scratch directory.',[['Identity','UID 1000 · no extra groups'],['Privilege rule','no_new_privs'],['Home','/run/agent-home'],['Program','/usr/local/bin/claude']],'In proxy mode the agent gets a temporary, budgeted token. In environment mode guest processes can read any credentials explicitly sent to them.',2],
 ['Box','Linux VM','QEMU boots a fresh Linux kernel and a filesystem in memory. The agent works on copied input files. It has no direct mount of the host project.',[['Compute',limitsInfo.vcpus+' vCPUs · '+limitsInfo.memoryMiB/1024+' GiB RAM'],['Storage','RAM only'],['Network','Loopback only'],['Job capacity','One delegation']],'On Linux the production launcher needs KVM. On macOS it needs Hypervisor Framework. Missing acceleration stops the job.',0],
 ['Cable','Virtio link','Think of this as a single cable with labeled messages. It carries the job, selected files, model traffic and the result. The host chooses the one socket the relay may use.',[['Device','virtio-serial'],['Frame header',limitsInfo.header+' bytes'],['Relay limit',limitsInfo.streams+' open streams'],['Guest listener','127.0.0.1:'+limitsInfo.port]],'This virtual serial port carries requests even though the guest has no network card. Approved model traffic can still contain source code.',1],
 ['Server','Host','RAPTOR runs on the host. It checks the runtime, selects the credential route and copies approved input. The guest cannot choose a new host path to read.',[['Linux','QEMU + KVM'],['macOS','QEMU + HVF'],['Outputs','Host validates reports'],['End of job','Supervisor reaps QEMU']],'QEMU and the guest image are trusted components. The operator must supply them from outside the project being inspected.',3]
];
function layer(i){
 if(playing) setPlay(false);
 const [icon,title,p,facts,note,guide]=inspect[i];
 $('#sheetInner').innerHTML=`<div class="sectiontop"><div class="kicker">${ico(icon)} LAYER ${pad(i+1)} / 04</div><button class="icon" id="closeSheet" aria-label="Close inspector">${ico('X')}</button></div><h2 id="sheetTitle">${title}</h2><p>${p}</p>${chips(facts)}<div class="note">${ico('CircleAlert',18)}<p>${note}</p></div>
 <div class="row"><a class="textlink" href="#guides/${guide}">Read guide ${ico('ArrowRight',16)}</a><button class="btn secondary sm" data-layer="${(i+1)%4}">Next layer ${ico('ChevronRight',16)}</button></div>`;
 $('#scene').dataset.layer=i; if(!$('#sheet').open)$('#sheet').showModal();
 $('#closeSheet').onclick=()=>$('#sheet').close();$('#closeSheet').focus({preventScroll:true});
}
function motion(){
 document.body.classList.toggle('still',stopMotion);
 const t=stopMotion?'Resume animations':'Pause animations';
 $('#motion').innerHTML=ico(stopMotion?'Play':'Pause',15,true);
 $('#motion').title=t;$('#motion').setAttribute('aria-label',t);
}
function navigate(reset=true){
 const [name,id]=location.hash.slice(1).split('/');route=['walkthrough','lab','guides','status'].includes(name)?name:'overview';
 if($('#sheet').open)$('#sheet').close();
 $('#nav').classList.remove('open');$('#menu').setAttribute('aria-expanded','false');
 all('header a').forEach(el=>{if(el.hash==='#'+route)el.setAttribute('aria-current','page');else el.removeAttribute('aria-current')});
 const onHero=['overview','walkthrough'].includes(route);
 $('#heroPage').hidden=!onHero;$('#other').hidden=onHero;
 playing=false;elapsed=0; labRun++;
 document.title='RAPTOR — '+({overview:'VM isolation',walkthrough:'Job walkthrough',lab:'Isolation lab',guides:'Field guides',status:'Build status'}[route]);
 if(onHero){
 $('#other').innerHTML='';tourIndex=route==='walkthrough'?Math.min(5,Math.max(0,parseInt(id)||0)):-1;
 renderTour();
 }else if(route==='lab')drawLab(id);
 else if(route==='guides')drawGuide(id);
 else drawBuild();
 if(reset)window.scrollTo(0,0);
}
function init(){
 $('#scene').innerHTML=machine();$('#menu').innerHTML=ico('Menu');$('#up').innerHTML=ico('ChevronRight',15);$('#wave').innerHTML=ico('Activity',22);
 $('.tinylogo').innerHTML=ico('Cpu',15);motion();
 $('#sheet').onclose=()=>{delete $('#scene').dataset.layer};
 $('#sheet').addEventListener('click',e=>{if(e.target===$('#sheet'))$('#sheet').close()});
 $('#menu').onclick=()=>{let open=$('#nav').classList.toggle('open');$('#menu').setAttribute('aria-expanded',open)};
 $('#motion').onclick=()=>{stopMotion=!stopMotion;motion();if(stopMotion&&playing)setPlay(false)};
 document.addEventListener('click',e=>{
 const b=e.target.closest('button,a');if(!b)return;
 if(b.dataset.layer!==undefined)layer(+b.dataset.layer);
 if(b.dataset.step!==undefined)goStep(+b.dataset.step,false);
 if(b.id==='start')goStep(0,!stopMotion);
 if(b.id==='play')setPlay(!playing);
 if(b.id==='detail'){tech=!tech;setPlay(false);renderTour()}
 if(b.dataset.speed){speed=+b.dataset.speed;updateSpeed()}
 if(b.dataset.copy!==undefined)copyText(b);
 if(b.closest('header')&&b.hash===location.hash)navigate();
 });
 window.addEventListener('keydown',e=>{
 if($('#sheet').open||e.target.matches('input,select,textarea'))return;
 if(e.key==='Escape'){$('#nav').classList.remove('open');$('#menu').setAttribute('aria-expanded','false')}
 if(route!=='walkthrough')return;
 if(e.key==='ArrowRight'||e.key==='ArrowLeft'){e.preventDefault();goStep(Math.min(5,Math.max(0,tourIndex+(e.key==='ArrowRight'?1:-1))),false)}
 if(e.key===' '&&!e.target.closest('button,a,summary')){e.preventDefault();setPlay(!playing)}
 });
 window.addEventListener('hashchange',()=>navigate());
 navigate(false);
}
