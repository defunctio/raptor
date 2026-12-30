const labs=[
 {name:'Input files',icon:'FolderClosed',head:'What reaches the guest?',body:'Choose one entry from an otherwise valid project. Watch the host decide whether to copy it.',nodes:[['HardDrive','Project'],['FileSearch','File filter'],['Box','Guest RAM']],guide:4,
 fields:[['Project entry',['src/main.py','README.md with an embedded secret','.env.local','.ssh/config','Symlink to an outside file','A '+(limitsInfo.fileMiB+1)+' MiB data file']]],
 decide:([file])=>{
 let pass=file<2,large=file===5;
 let why=['A regular single-link file under the size limit is copied. The guest sees the original absolute path and can read the copy.','The filter checks names, file types and limits. It does not search ordinary source files for secrets. Review inputs before running a job.','Names beginning with .env are skipped, including environment-specific variants. The remaining files can still transfer.','The host skips common credential directories such as .ssh before it descends into them.','The snapshot walker skips symbolic links. Their targets never enter the copy through those links.','The '+limitsInfo.fileMiB+' MiB per-file limit is a hard stop for this eligible file. RAPTOR aborts setup before the agent starts.'][file];
 return [pass?'Copied into RAM':large?'Setup stopped':'Entry skipped',why,pass?2:1,pass?file?'warn':'ok':large?'deny':'warn',['Inspect the declared input root',pass?'File eligible for inclusion':large?'File exceeds '+limitsInfo.fileMiB+' MiB':'Exclude this entry',pass?'F + B frames delivered':large?'No G frame sent':'Continue with the next entry']]
 }},
 {name:'Provider route',icon:'Cable',head:'Where can a request go?',body:'The guest has only loopback. Choose a credential mode and see what the host relay can reach.',nodes:[['Bot','Guest CLI'],['Cable','Host relay'],['Cloud','Provider']],guide:2,
 fields:[['Credential mode',['Dispatcher token','Environment']],['Destination',['Approved model via child route','Management socket','Child route unavailable'],['Approved provider · 443','Unlisted hostname · 443','Approved provider · 80']]],
 decide:([mode,dest])=>{
 const missing=mode===0&&dest===2,allow=dest===0;
 let why=mode?['The enforced proxy accepts a connection to a listed provider on port 443. Guest processes can read any credential that the operator forwarded.','The host proxy denies this hostname. The offline probe exercises a denied connection and checks for HTTP 403.','A listed name alone is insufficient. The guest proxy allows provider connections on port 443 only.'][dest]:['The child socket takes a budgeted token and forwards the approved request. Provider credentials remain with the dispatcher.','The host binds the relay to llm-child.sock. There is no guest operation to select the token-management socket.','Proxy mode requires the separate child socket. Without it, setup stops before boot. There is no automatic switch to environment credentials.'][dest];
 return [allow?'Route allowed':missing?'Setup stopped':'Route blocked',why,allow?2:missing?0:1,allow?'ok':'deny',[missing?'Check dispatcher configuration':'Request the selected route',missing?'No guest started':mode?'Check hostname and port':'Peer fixed by host',allow?'Forward to approved provider':'No provider traffic for this request']]
 }},
 {name:'Report return',icon:'FileText',head:'What can persist?',body:'Choose the job type and a proposed result. All examples assume a successful CLI exit and small files.',nodes:[['FileText','Guest report'],['ShieldCheck','Host checks'],['HardDrive','Run folder']],guide:4,
 fields:[['Job type',['Skill','Finding review','Build advice']],['Proposed report',['New report.md','Existing report.md','proxy-events.jsonl','New script.sh','New findings.csv','checklist.json','sandbox-activity.txt']]],
 decide:([job,file])=>{
 let allowed=!job&&(file===0||file===4);
 let why=job?'This is a read-only delegation. The caller grants no report directory. Its result returns through the capped output streams.':['A new Markdown file is eligible. The host can create it only after the machine exits and the complete result passes validation.','Even a valid report suffix cannot authorize an overwrite. The host refuses the name collision before creating files.','The host reserves this name for its own proxy evidence. A guest cannot supply or replace the official record.','The guest export filter skips files outside the permitted report suffixes. A script cannot be published through this channel.','CSV is an accepted type. Only new files can be created. The contents still need review before use.','The host supplies verified inventory data when available. A guest may rebuild its copy, but it cannot publish that copy as the host checklist.','Activity records belong to the host. A file written under this name in guest RAM cannot become host evidence.'][file];
 return [allowed?'Created after teardown':job?'No file grant':file===3?'File skipped':'Report refused',why,allowed?2:job||file===3?0:1,allowed?'ok':'deny',[job?'No report directory granted':file===3?'Unsupported suffix':'Offer guest report',job||file===3?'No report bytes sent':file===2||file>=5?'Reserved host name':file===1?'Name collision':'Validate path and size',allowed?'Create a new file':'No host file written']]
 }},
 {name:'Failure paths',icon:'PowerOff',head:'What if the job fails?',body:'Interrupt the example at different moments. The host owns the lifetime of the entire VM.',nodes:[['ShieldCheck','Admission'],['Box','Virtual machine'],['PowerOff','Cleanup']],guide:0,
 fields:[['Event',['No hardware acceleration','Incompatible guest handshake','Target changed before launch','Timeout during execution','Connection lost after launch','Normal completion','Review batch interrupted','Supervisor fails to exit','Charge still pending']]],
 decide:([n])=>{
 const events=[
 ['Launch refused','Production requires KVM or HVF. RAPTOR cannot proceed with this VM job. It never starts an unsandboxed host agent.',0,'deny',['Accelerator unavailable','No QEMU process started','No fallback to host']],
 ['Guest rejected','The expected V message never arrived in a compatible form. No prompt or project snapshot is sent to this guest. QEMU is killed and reaped.',1,'deny',['Start QEMU','Unexpected V frame','Destroy guest before job transfer']],
 ['Job withheld','After the guest acknowledges staging, the host rechecks the target. A mismatch prevents the G authorization and the VM is reaped.',1,'deny',['Stage the inputs','Target recheck failed','Withhold G and reap QEMU']],
 ['Timed out','A single deadline includes boot, transfer and execution. The host tears down the VM, raises a timeout and does not publish reports.',2,'warn',['Exchange V, J, F/B, A and G','Job deadline expired','Kill and wait for QEMU']],
 ['Result uncertain','The job may have run and incurred cost after G. The host treats this as an execution failure. It avoids retrying it as a setup error.',2,'warn',['Authorize execution','Channel lost after G','Reap guest, withhold reports']],
 ['Machine removed','The agent exits successfully. The host reads the result and tears down the machine before publishing any eligible skill reports.',2,'ok',['Validate host and inputs','Receive exit status 0','Reap QEMU before publication']],
 ['Batch cancelled','The host skips queued reviews and closes active VM channels in this batch. It collects usage from started reviews before returning the interruption.',2,'warn',['Stop the queue','Close active channels','Reap guests and collect usage']],
 ['Publication blocked','The supervisor fails to exit in time. The host stops the private process group and waits for cleanup. A received charge still counts, even if the guest already reported success.',2,'deny',['Receive terminal frame','Stop stalled group','Keep usage and withhold files']],
 ['Cost is a lower bound','After revocation the host waits up to five seconds for pending requests. Unfinished charges keep their pending status in the host summary.',2,'warn',['Revoke child token','Wait for settlement','Record known cost and pending state']]
 ];return events[n]
 }}
];
const lead=(k,h,p)=>`<div class="pageHead enter"><div class="kicker"><span class="dash"></span>${k}</div><h1>${h}</h1><p>${p}</p></div>`;
function tabs(items,idx,key){
 return `<div class="tabrow" aria-label="${key} topics">${items.map((v,i)=>`<a href="#${key}/${i}" ${i===idx?'aria-current="page"':''}>${ico(v.icon,18)}${v.name}</a>`).join('')}</div>`;
}
function drawLab(id){
 const i=labs[+id]?+id:0, l=labs[i];let selected=[0,0],result;
 $('#other').innerHTML=lead('Interactive demos','Isolation lab<span>.</span>','Change one decision at a time. These simulations run in your browser using sample data. They never access your files, start QEMU or call a provider.')+tabs(labs,i,'lab')+
 `<section class="labPanel enter"><div class="testSetup"><h2>${l.head}</h2><p>${l.body}</p><div id="testFields"></div><button class="btn primary" id="runLab">${ico('Play',16,true)} Run simulation</button></div>
 <div class="testResult"><div class="sectiontop"><span class="kicker">${ico('Activity',18)} Decision trace</span><span class="badge" id="labState"></span></div>
 <div class="routeMap">${l.nodes.map(([ic,word],n)=>`<div class="routeNode" id="rn${n}"><div>${ico(ic,28)}</div>${word}</div>`).join('')}</div>
 <div id="log"></div><div id="result" role="status"></div>
 </div></section>
 <div class="endLink"><a class="textlink" href="#guides/${l.guide}">Read the technical guide ${ico('ArrowRight',16)}</a></div>`;
 function drawFields(){
 $('#testFields').innerHTML=l.fields.map(([label,opts,other],n)=>`<label>${label}<span><select data-choice="${n}">${(other&&selected[0]===1?other:opts).map((s,j)=>`<option value="${j}" ${selected[n]===j?'selected':''}>${s}</option>`).join('')}</select>${ico('ChevronDown',16)}</span></label>`).join('');
 }
 function clear(){
 labRun++;result=l.decide(selected);$('#labState').textContent='Ready';
 $('#labState').className='badge';$('#runLab').disabled=false;
 $('#runLab').innerHTML=ico('Play',16,true)+'Run simulation';
 all('.routeNode').forEach(el=>el.className='routeNode');
 $('#log').innerHTML='<span class="prompt">&gt;_</span> Awaiting simulation';
 $('#result').innerHTML=`<p class="idle">${['Will the entry become part of the input snapshot?','Can the relay forward this request?','Can a new report reach the run folder?','Will this job get permission to start?'][i]}</p>`;
 }
 async function run(){
 const token=++labRun;const wait=()=>new Promise(r=>setTimeout(r,stopMotion?0:490));
 const [label,why,cut,tone,lines]=result;
 $('#runLab').disabled=true;$('#labState').textContent='Running';$('#labState').className='badge';$('#result').innerHTML='';$('#log').innerHTML='';
 all('.routeNode').forEach(el=>el.className='routeNode');
 for(let j=0;j<3;j++){
  let el=$('#rn'+j);el.classList.add('active');
  if(j>cut)el.classList.add('skipped');
  await wait();if(labRun!==token)return;
  el.classList.remove('active');el.classList.add(j===cut?tone:j<cut?'ok':'skipped');
  $('#log').insertAdjacentHTML('beforeend',`<div class="enter"><b>${pad(j+1)}</b> ${lines[j]}</div>`);
 }
 $('#result').innerHTML=`<div class="enter"><h3 class="${tone}">${ico(tone==='ok'?'CircleCheck':tone==='warn'?'CircleAlert':'Ban',21)}${label}</h3><p>${why}</p></div>`;
 $('#labState').className='badge '+tone;$('#labState').textContent='Complete';
 $('#runLab').innerHTML=ico('RotateCcw',17)+'Run again';$('#runLab').disabled=false;
 }
 drawFields();clear();
 $('#testFields').onchange=e=>{let n=+e.target.dataset.choice;selected[n]=+e.target.value;
 if(i===1&&n===0){selected[1]=0;drawFields();$('[data-choice="0"]').focus()}clear()};
 $('#runLab').onclick=run;
}
