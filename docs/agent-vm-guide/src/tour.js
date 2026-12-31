const steps=[
 ['ShieldCheck','Preflight','Check the host','Can this job run?','RAPTOR checks the VM image, hardware acceleration and credential route. If a requirement is missing, the job stops here. It never launches the delegated agent on the host.',
 'AgentVM.discover() selects KVM on Linux or HVF on macOS. The launcher checks the image directory, kernel and initramfs, refuses a probe image and rejects unsafe permissions.','core/config/agent_vm.py','x86-64 → q35   /   arm64 → virt','Try a missing accelerator','#lab/3'],
 ['Power','Boot','Start a clean VM','Boot a private Linux VM.','QEMU starts one new machine for the job. It has its own kernel and memory, with no shared host disk or network card. A version check confirms the guest speaks the expected protocol.',
 'A supervisor starts QEMU in a separate process group. The host waits for the exact V greeting within the job deadline and a '+limitsInfo.bootSeconds+' second boot limit.','core/sandbox/agent_vm/runner.py','-smp '+limitsInfo.vcpus+'  -m '+limitsInfo.memoryMiB+'  -nic none','See the boot requirements','#guides/3'],
 ['FolderClosed','Snapshot','Copy selected files','Copy only the inputs.','The host sends the prompt and a filtered copy of the project. The agent gets read-only source files. Links, .env files and common credential folders stay behind. Secrets written in ordinary code can still cross.',
 'J carries the job. F and B transfer files with modification times. The host validates inventory handoffs and withholds the run record. An empty F ends input. The guest replies with A.','core/sandbox/agent_vm/transfer.py','J   →   F + B   →   F ∅   ←   A','Test the file filter','#lab/0'],
 ['Bot','Execute','Run the agent','Give the agent one job.','The host checks that the target is still the one it approved. Only then can the agent start. Model requests travel over the serial link to a single route selected by the host.',
 'After the final recheck, the host sends G. The guest starts the CLI as UID 1000 with no_new_privs. Its loopback relay multiplexes up to '+limitsInfo.streams+' streams to a dispatcher child socket or a restricted HTTPS proxy.','core/sandbox/agent_vm/guest.py','A   ←   recheck   →   G','Compare credential modes','#guides/2'],
 ['FileCheck2','Collect','Validate results','Check what comes back.','The host collects text and an exit status. Only skill jobs can also send new report files. It checks names and sizes and holds the files in memory until the machine is gone.',
 'The tags 1 and 2 identify stdout and stderr on control channel zero. The host caps each stream at '+limitsInfo.pipeMiB+' MiB. A successful skill can send F and B report records before R, the signed 32-bit exit status.','core/sandbox/agent_vm/transfer.py','stdout + stderr   →   reports   →   R','Try publishing a report','#lab/2'],
 ['PowerOff','Teardown','Destroy the VM','Leave no VM running.','The host closes a lifetime pipe. The supervisor stops QEMU and waits for it to exit, even if the worker dies. Only successful skill jobs can publish new reports after cleanup.',
 'The supervisor checks its parent and the lifetime pipe. A cleanup failure blocks publication. The host retains usage, revokes the child token and checks for pending charges.','core/sandbox/agent_vm/supervise.py','close pipe   →   reap   →   publish if eligible','See implementation status','#status']
];
let speed=1,progressID=0;
const intro=()=>`<div class="intro enter"><div class="kicker"><span class="dash"></span>DELEGATED AGENT ISOLATION</div>
<h1>One agent.<br><span>One VM.</span></h1>
<p>RAPTOR runs each tool-enabled delegation in a fresh Linux virtual machine. See what gets in, what comes out, and what disappears when the job ends.</p>
<div class="buttons"><button id="start" class="btn primary">${ico('Play',17,true)} Play walkthrough</button>
<a href="#lab" class="btn secondary">${ico('FlaskConical',18)} Try the lab</a></div></div>`;
function stageBar(){
 $('#stages').innerHTML=steps.map(([icon,label,action],i)=>`<button data-step="${i}" class="stage ${i===tourIndex?'current':(i<tourIndex?'past':'')}" ${i===tourIndex?'aria-current="step"':''}><span class="stageNode">${ico(i<tourIndex?'Check':icon,23)}</span><span class="stageName"><span>${pad(i+1)}</span>${label}</span><span class="stageNote">${action}</span><i class="rail"></i></button>`).join('');
 $('#hint').innerHTML=tourIndex===-1?'Select any stage to explore '+ico('ArrowRight',15):'Step '+pad(tourIndex+1)+' <span>/</span> 06';
}
function renderTour(){
 const i=tourIndex;
 $('#scene').dataset.phase=i;$('.hero').classList.toggle('inTour',i>=0);
 stageBar();illustrate(i);
 if(i===-1){$('#story').innerHTML=intro();return}
 const [icon,label,action,h,p,detail,path,line,target,url]=steps[i];
 $('#story').innerHTML=`<article class="stepView enter"><div class="sectiontop"><span class="kicker">${ico(icon,17)} ${pad(i+1)} / ${label}</span><button class="toggle" id="detail" aria-pressed="${tech}">${ico('CodeXml',15)} Technical <i></i></button></div>
 <h1>${h}</h1><p aria-live="polite">${tech?detail:p}</p>
 ${tech?`<div class="source"><code>${line}</code><small>${path}</small></div>`:`<a class="textlink" href="${url}">${target} ${ico('ArrowRight',16)}</a>`}
 <div class="player">
 <button class="icon" aria-label="Previous stage" data-step="${i-1}">${ico('SkipBack',18)}</button>
 <button id="play" aria-label="Play walkthrough"></button>
 <button class="icon" aria-label="${i===5?'Replay':'Next stage'}" data-step="${i===5?0:i+1}">${ico(i===5?'RotateCcw':'SkipForward',18)}</button>
 <div class="prog"><span></span></div><button class="speed" data-speed="1.5">1×</button>
 <a class="icon" href="#overview" aria-label="Exit walkthrough">${ico('X',18)}</a></div></article>`;
 updateSpeed();showPlay();
}
function updateSpeed(){let s=$('.speed');s.textContent=speed+'×';s.dataset.speed=speed===1?1.5:speed===1.5?2:speed===2?.75:1;s.title='Change playback speed'}
function goStep(i,play){
 if(i<0){location.hash='overview';return}
 const hash='#walkthrough/'+i;
 if(route!=='walkthrough') history.pushState(null,'',hash);else history.replaceState(null,'',hash);
 navigate(false); if(scrollY>140)window.scrollTo(0,0);
 if(play)setPlay(true)
}
function showPlay(){
 const el=$('#play'); if(!el)return;
 const name=playing?'Pause':elapsed>=1&&tourIndex===5?'Replay':'Play';
 el.innerHTML=ico(name==='Replay'?'RotateCcw':name,17,name!=='Replay');el.setAttribute('aria-label',name+' walkthrough');el.title=name;
 $('.prog span').style.width=((Math.max(0,tourIndex)+elapsed)/6*100)+'%';
}
function setPlay(on){
 cancelAnimationFrame(progressID);if(on&&elapsed>=1&&tourIndex===5){goStep(0,true);return}
 playing=on;showPlay();if(!on)return;
 lastFrame=performance.now();
 const loop=t=>{
 if(!playing||!$('#play'))return;
 if(!document.hidden)elapsed+=Math.min(100,t-lastFrame)*speed/(tech?17500:12300);
 lastFrame=t;
 if(elapsed>=1){if(tourIndex===5){elapsed=1;setPlay(false)}else goStep(tourIndex+1,true);return}
 $('.prog span').style.width=((tourIndex+elapsed)/6*100)+'%';progressID=requestAnimationFrame(loop)
 };progressID=requestAnimationFrame(loop)
}

// A narrated sample skill job, synchronized to the six chapter states.
function illustrate(i){
 const e=$('#scene');e.querySelector('.cue')?.remove();
 if(i<0)return;
 const checks=rows=>rows.map(([icon,label,verdict],j)=>`<div class="checkLine" style="--delay:${.4+j*.68}s">${ico(icon,16)}<span>${label}</span><b class="${verdict==='Skip'?'warn':'ok'}">${verdict||ico('CircleCheck',16)}</b></div>`).join('');
 const content=[
 `<div class="matrix"><h4>${ico('ShieldCheck',17)} Sample skill job</h4>${checks([['HardDrive','Image permissions'],['Cpu','KVM available'],['Cable','Provider route']])}</div>`,
 `<div class="bootLogo">${ico('Box',45)}<strong>Linux ready</strong><span>${runtime.version}</span></div>`,
 `<div class="matrix"><h4>${ico('FolderClosed',17)} Input snapshot</h4>${checks([['FileCode2','src/main.py','Copy'],['FileLock2','.env.local','Skip'],['FileText','README.md','Copy']])}</div>`,
 `<div class="smallCue"><span class="light"></span>Agent running · UID 1000</div>`,
 `<div class="smallCue">${ico('FileCheck2',18)} report.md <b>${ico('ArrowDown',17)} 12 KiB</b></div>`,
 `<div class="matrix"><h4>${ico('CheckCheck',18)} Skill complete</h4>${checks([['PowerOff','VM destroyed'],['FileText','report.md saved']])}</div>`
 ][i];
 e.insertAdjacentHTML('beforeend',`<div class="cue cue${i}">${content}</div>`);
}
