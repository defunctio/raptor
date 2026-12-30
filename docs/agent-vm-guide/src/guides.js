const guideSections=[
 {name:'Architecture',icon:'Layers3',title:'Who controls the machine?',source:'core/llm/cc_agent.py'},
 {name:'Wire protocol',icon:'Binary',title:'One cable, many messages',source:'core/sandbox/agent_vm/protocol.py'},
 {name:'Credentials',icon:'LockKeyhole',title:'How the agent calls a model',source:'core/llm/cc_agent.py'},
 {name:'Setup & tests',icon:'SquareTerminal',title:'Build and verify a guest',source:'docs/agent-vm.md'},
 {name:'Limits',icon:'Gauge',title:'What fits through the boundary?',source:'core/sandbox/agent_vm/transfer.py'}
];
const guideNote=text=>`<div class="note">${ico('CircleAlert',18)}<p>${text}</p></div>`;
const command=text=>`<div class="command"><code>${safe(text)}</code><button class="icon" data-copy aria-label="Copy command" title="Copy command">${ico('Copy',17)}</button></div>`;
async function copyText(btn){
 const text=btn.previousElementSibling.innerText;
 try{await navigator.clipboard.writeText(text);toast('Command copied')}
 catch(e){const r=document.createRange();r.selectNodeContents(btn.previousElementSibling);getSelection().removeAllRanges();getSelection().addRange(r);toast('Command selected. Use Copy.')}
}
const toggleRow=(choices,sel,attr)=>`<div class="switchRow">${choices.map((c,n)=>`<button data-${attr}="${n}" aria-pressed="${n===sel}">${c}</button>`).join('')}</div>`;
const docLink=(file,txt)=>out(github+'/blob/'+revision+'/'+file,txt||file);
const accordion=(data,open=0)=>data.map(([h,p,file],i)=>`<details ${open===i?'open':''}><summary>${h}${ico('ChevronDown',18)}</summary><div><p>${p}</p>${file?docLink(file):''}</div></details>`).join('');
const flow=(data)=>`<div class="flow">${data.map(([icon,title,sub])=>`<div>${ico(icon,24)}<strong>${title}</strong><small>${sub}</small></div>`).join('<i></i>')}</div>`;
function arch(){
 return `<p>Imagine asking RAPTOR to review a project. The parent process chooses the inputs and tools. A disposable machine reads a copy, uses the model route and returns a bounded result. The host keeps control of the original files.</p>
 ${flow([['Laptop','RAPTOR host','Policy and inputs'],['Cable','Serial link','Framed messages'],['Box','Linux guest','One agent job']])}
 <h3>What changed from a host sandbox?</h3>
 <p>A host sandbox such as macOS Seatbelt restricts a process that still shares the host kernel. This path boots a separate Linux kernel with QEMU for each tool-enabled delegation. An unavailable VM blocks that delegation even when a host sandbox is available.</p>
 <h3>Three ways into the same launcher</h3>
 <p>Each caller passes a tool list, a deadline, selected roots and a final check to <code>run_cc_agent()</code>. That function verifies the guest CLI and strict MCP configuration, prepares credentials and calls <code>run_agent_vm()</code>.</p>
 ${accordion([
 ['Skill dispatch','A RAPTOR skill receives its approved context and a guest copy of the run directory. It can offer new reports. The parent owns the lifecycle, credential records and proxy evidence.','core/orchestration/skill_dispatch.py'],
 ['Per-finding review','The reviewer uses the supplied finding and read-only project context to return a structured answer. The parent consumes the captured result. No report directory is granted.','packages/llm_analysis/cc_dispatch.py'],
 ['Build flag advice','When enabled, the adviser can read, search and match files to suggest build options. Its allowed tool list is Read, Grep and Glob. The launcher grants no report directory.','core/build/build_detector.py']
 ])}
 <h3>What stays on the host?</h3>
 ${accordion([
 ['Inventory handoff','RAPTOR resolves a registered project inventory or a run-local checklist before transfer. The guest receives ordinary copies. It can rebuild its own inventory in RAM. Host locks, project links, signatures and lifecycle records stay with the parent. The withheld run record appears as an empty read-only mount.','core/sandbox/agent_vm/transfer.py'],
 ['Supervisor ownership','The worker holds the write end of a private pipe. A supervisor in a separate process group checks the pipe and the identity of its parent. Worker death closes the job even if another process retains a duplicate writer. The supervisor stops QEMU and waits for it to exit.','core/sandbox/agent_vm/supervise.py'],
 ['Cancellation and budget stops','An interrupted review batch cancels queued work and closes active channels for that batch. The host reaps the guests and collects charges from started work. A run-level budget refusal also stops sibling stages and prevents a fallback call.','core/sandbox/agent_vm/cancellation.py']
 ],-1)}
 <h3>Where the guarantee ends</h3>
 <p>The rule covers tool-enabled Claude Code jobs that RAPTOR launches. Other sandboxed subprocesses, tool-free model calls and agents launched independently by an interactive CLI keep their own policies.</p>
 ${guideNote('The operator must trust the host, QEMU and the guest image. Isolation cannot prevent prompt injection, disclosure to an approved model endpoint or misleading results. Treat returned content as untrusted.')}`
}
const frameNotes=[
 ['V','Version','Guest → Host','The host expects '+runtime.version+' before sending job data. The offline image announces '+runtime.probe+'. The two versions are intentionally distinct.'],
 ['J','Job','Host → Guest','The JSON request carries CLI arguments, selected environment variables, input roots, prompts, output permission and a time budget. The cap is '+limitsInfo.jobMiB+' MiB.'],
 ['F','Input','Host → Guest','An input header starts with a signed '+limitsInfo.mtime+'-byte modification time in nanoseconds and an absolute path. An empty F ends the entire snapshot.'],
 ['B','File data','Host → Guest','The file body follows its header. A file may contain up to '+limitsInfo.fileMiB+' MiB. The guest stages it in RAM and restores its recorded modification time.'],
 ['A','Ready','Guest → Host','The guest has staged input and prepared the loopback listener. The host rechecks the original target while the agent waits.'],
 ['G','Go','Host → Guest','This authorizes one execution. A later connection loss can represent a billed job. The host treats that loss as an execution failure.'],
 ['O','Open','Guest → Host','Open a numbered stream to the one host-selected peer. Stream numbers increase throughout a job.'],
 ['D','Data','Either direction','Transfer up to '+limitsInfo.chunkKiB+' KiB on an open stream. The example uses stream one. The relay bounds each pending write queue.'],
 ['C','Close','Either direction','Finish a stream. Bytes queued for an existing peer can drain. A new stream gets a new number.'],
 ['1','Stdout','Guest → Host','Capture standard output on channel zero. Received usage can still be accounted for if the job later fails.'],
 ['2','Stderr','Guest → Host','Capture standard error separately. Each output stream is capped at '+limitsInfo.pipeMiB+' MiB.'],
 ['F','Report','Guest → Host','A successful skill offers a relative report path. The host rejects reserved names, unsafe paths and duplicate destinations.'],
 ['B','File end','Guest → Host','The guest sends the report in chunks. A zero-length B ends that file. The host checks the total size before publication.'],
 ['R','Result','Guest → Host','A signed, big-endian 32-bit status ends the job. The host waits for successful teardown before creating permitted reports for a zero exit status.'],
 ['X','Error','Guest → Host','The guest reports failure without disclosing exception text. The host withholds reports and keeps any received usage.']
];
const messages=frameNotes.map(([tag,label,dir,note],i)=>{
 const [actual,channel,size]=runtime.examples[i];
 if(actual!==tag)throw Error('Frame reference mismatch');
 return [tag,label,dir,channel,size,note];
});
function wireGuide(n){
 const [tag,name,dir,channel,bytes,p]=messages[n];
 return `<p>Virtio serial is the guest’s link to RAPTOR. Every message starts with the same nine bytes. Choose a header to inspect. These synthetic examples show both directions and alternative outcomes.</p>
 <div class="frameBox">
 <div class="messageKeys">${messages.map(([t,title],i)=>`<button data-frame="${i}" aria-pressed="${i===n}"><b>${t}</b>${title}</button>`).join('')}</div>
 <div class="frameBody enter">
 <div class="sectiontop"><h3>${name}</h3><span class="kicker">${dir}</span></div>
 <div class="bytes">${[['Tag',tag.charCodeAt(0),1],['Channel',channel,4],['Length',bytes,4]].map(([label,num,len])=>`<div><span>${label}</span><div>${num.toString(16).padStart(len*2,'0').toUpperCase().match(/../g).map(b=>`<b>${b}</b>`).join('')}</div></div>`).join('')}</div>
 <code>Header 9 B &nbsp; + &nbsp; payload ${bytes.toLocaleString('en-US')} B</code><p>${p}</p></div></div>
 <h3>How to read these bytes</h3>
 <p>The first byte is an ASCII tag. Two unsigned 32-bit numbers follow in network byte order, first the channel and then the payload size. The examples come from the local frame encoder. The same file tags carry different payloads in each direction.</p>
 ${accordion([['Why the handshake matters','Version matching detects an incompatible guest. It cannot prove who built the image. The host separately validates ownership, permissions and paths, and the operator supplies a trusted image.','core/config/agent_vm.py'],['How reports travel back','Report F messages contain a relative path. B messages carry data, and an empty B closes a report. The host independently enforces file type, path and byte limits.','core/sandbox/agent_vm/transfer.py']],-1)}`
}
function credentials(n){
 return `<p>There is no guest network card. A model request starts on the VM’s loopback listener at <code>127.0.0.1:${limitsInfo.port}</code> and crosses the serial link. The host controls the next hop.</p>
 ${toggleRow(['Dispatcher proxy','Environment'],n,'mode')}
 <div class="enter">
 ${flow([['Bot','Guest CLI',n?'Provider credential':'Temporary token'],['Cable','Host relay','One destination'],[n?'ShieldCheck':'Server',n?'HTTPS proxy':'Dispatcher',n?'Allowed hosts · 443':'llm-child.sock']])}
 <h3>${n?'Explicit credential forwarding':'A token scoped to the child'}</h3>
 <p>${n?'Without a dispatcher this is the default. RAPTOR forwards a narrow list of provider settings and authorization variables. The host proxy enforces approved provider names on port 443, including in audit mode.':'When RAPTOR_LLM_SOCKET points to the dispatcher, proxy mode is the default. RAPTOR asks for a short-lived token with a spend budget. Only the separate child socket is reachable through the relay.'}</p>
 ${chips(n?[['Mode','RAPTOR_CC_CREDENTIAL_MODE=env'],['Visible in guest','Selected provider credentials'],['Host control','Provider allowlist on port 443'],['Operator action','Use a limited credential']]:[['Mode','RAPTOR_CC_CREDENTIAL_MODE=proxy'],['Visible in guest','Budgeted child token'],['Kept on host','Provider key and management socket'],['End of job','Revoke, then check spend']])}
 ${guideNote(n?'Every guest process able to inspect the delegated environment could read a forwarded credential. Local login files and keychain access are unavailable.':'A missing child socket or a failed token request stops proxy setup. The host asks for revocation before checking final spend.')}
 </div><h3>How is an interrupted job charged?</h3>
 <p>After requesting revocation, the host waits up to five seconds for the dispatcher to finish booking requests. For a reviewer, the larger of the dispatcher booking and valid CLI cost counts once. A timeout, lost connection or cleanup failure can still carry usage.</p>
 ${accordion([['Interpreting incomplete usage','Pending means a request is still running. Unpriced means the dispatcher lacks a price. Unavailable covers gaps such as failed verification or missing usage scans. Each leaves a lower bound on the cost. A displayed zero can still be incomplete.','core/llm/cc_agent.py']],-1)}
 <h3>What data can still leave?</h3><p>Either mode can transmit prompts and source data to an approved provider. Keep sensitive content outside the submitted inputs, including source files and custom instructions.</p>
 <a href="#lab/1" class="textlink">Simulate a route decision ${ico('ArrowRight',16)}</a>`
}
function setup(n){
 return `<p>Use a trusted checkout and host. Docker Buildx assembles the guest image from selected committed files and Linux packages. QEMU runs the VM. Docker can be stopped after the build.</p>
 ${toggleRow(['Linux · KVM','macOS · HVF'],n,'os')}
 <div class="enter"><h3>01 &nbsp; Prepare the host</h3><p>${n?'Install a current QEMU build signed for Apple’s Hypervisor Framework. Homebrew supplies the qemu package. On Apple Silicon, use the arm64 Linux guest and an arm64 Linux executable.':'Install the system QEMU package for your CPU. On Debian use qemu-system-x86 for x86-64 or qemu-system-arm for arm64. Check that the operator can read and write /dev/kvm.'} Host and guest architectures must match. A local Buildx builder must support Linux containers.</p>
 ${command(n?'uname -m\ncommand -v qemu-system-$(uname -m | sed s/arm64/aarch64/)':'uname -m\ntest -r /dev/kvm && test -w /dev/kvm && echo "KVM accessible"')}</div>
 <h3>02 &nbsp; Boot an offline probe</h3>
 <p>Run these commands from the project root. Use a fresh image directory. This probe uses a synthetic CLI with its own handshake. It exercises a local echo service, blocked proxy traffic, file isolation and timeout cleanup without making a model call.</p>
 ${command('vm/agent/build --probe "$HOME/.config/raptor/agent-vm-probe"\nAGENT_VM_TEST_IMAGE="$HOME/.config/raptor/agent-vm-probe" \\\n  uv run pytest -m integration core/sandbox/tests/test_agent_vm_native.py')}
 <p>Confirm that the integration cases actually run. A skipped check does not verify the guest. For a software-only test, prefix the test invocation with <code>AGENT_VM_TEST_ACCEL=tcg</code>. Production accepts hardware acceleration only.</p>
 <h3>03 &nbsp; Build the production image</h3>
 <p>Replace the placeholder with an absolute path to a verified standalone Linux Claude Code binary. Keep the binary, image and build cache private. Choose an unused directory outside every target and run tree.</p>
 ${command('vm/agent/build /absolute/path/to/linux-claude "$HOME/.config/raptor/agent-vm"')}
 <p>Check for <code>vmlinuz</code> and <code>initramfs.cpio.gz</code>. The launcher validates file types, links, permissions and ownership. Set <code>RAPTOR_CC_VM_DIR</code> to an absolute path if you choose a different directory. Rebuild after changing the guest protocol, helpers, dependencies or CLI.</p>
 <h3>04 &nbsp; Verify the host checks</h3>
 ${command('uv run pytest -m \'not integration\' core/sandbox/tests/test_agent_vm*.py')}
 <p>These commands describe the pinned runtime. The follow-up checks for native hardware and a live CLI are tracked separately in ${out(github+'/issues/6','#6')} and ${out(github+'/issues/7','#7')}.</p>
 <p>Run the fast admission, protocol and report tests. Read the credential guide before enabling a provider. A successful probe verifies the synthetic path. A real CLI and model route need a separate acceptance check.</p>
 ${guideNote('These commands are reference material. Copying them does not execute them. The image builder downloads dependencies and reads the supplied binary. Use a trusted local builder.')}`
}
function limits(){
 return `<p>Each simultaneous job gets a separate guest. Move the slider to estimate the total configured guest memory for an example workload.</p>
 <div class="memory"><div class="sectiontop"><label for="jobs">Concurrent jobs</label><strong id="jobsCount">3</strong></div>
 <input id="jobs" type="range" min="1" max="8" value="3" step="1">
 <div id="miniVMs"></div><p id="estimate" aria-live="polite"></p><small>Illustrative workload. Allow extra capacity for QEMU and the host.</small></div>
 <h3>Input and execution</h3>
 ${chips([['Snapshot',limitsInfo.inputMiB+' MiB total · '+limitsInfo.fileMiB+' MiB per file'],['Tree',limitsInfo.entries.toLocaleString('en-US')+' entries · depth 64'],['Job metadata and prompts',limitsInfo.jobMiB+' MiB combined'],['Guest resources',limitsInfo.vcpus+' vCPUs · '+limitsInfo.memoryMiB/1024+' GiB RAM'],['Relay',limitsInfo.streams+' open streams · '+limitsInfo.chunkKiB+' KiB data chunks'],['Pending writes',limitsInfo.pendingMiB+' MiB per queue'],['Timeout','Boot + transfer + execution']])}
 <h3>Output and publication</h3>
 ${chips([['Captured text',limitsInfo.pipeMiB+' MiB stdout · '+limitsInfo.pipeMiB+' MiB stderr'],['Skill reports',limitsInfo.reports.toLocaleString('en-US')+' files · '+limitsInfo.outputMiB+' MiB total'],['Single report',limitsInfo.fileMiB+' MiB'],['Allowed suffixes',limitsInfo.suffixes.join('  ')],['Host file mode','0600 · new directories 0700']])}
 <p>The host rejects hidden paths, reserved evidence names and overwrites. It creates new reports only for a successful skill after teardown. Reviewed content remains untrusted even when its filename passes every check.</p><a class="textlink" href="#lab/2">Try the report filter ${ico('ArrowRight',16)}</a>`
}
function drawGuide(id){
 const i=guideSections[+id]?+id:0,g=guideSections[i];
 $('#other').innerHTML=lead('Technical reference','Field guides<span>.</span>','Start with the architecture, inspect a message byte by byte, or follow the operator setup steps.')+tabs(guideSections,i,'guides')+
 `<section class="guide enter"><aside><div class="guideNo">${ico(g.icon,27)} GUIDE ${pad(i+1)}</div><h2>${g.title}</h2>
 <div class="readSource">${docLink(g.source,'View source')}</div><div class="related"><h4>Keep exploring</h4><a href="#walkthrough">Walk through a job ${ico('ChevronRight',15)}</a><a href="#lab">Run a simulation ${ico('ChevronRight',15)}</a><a href="#status">Check progress ${ico('ChevronRight',15)}</a></div></aside>
 <article id="guideBody"></article></section>
 <div class="endLink"><a href="#guides/${(i+1)%guideSections.length}" class="textlink">Next guide · ${guideSections[(i+1)%guideSections.length].name} ${ico('ArrowRight',16)}</a></div>`;
 function content(n){
 $('#guideBody').innerHTML=[arch,wireGuide,credentials,setup,limits][i](n);
 if(i===4){
 const slider=$('#jobs');slider.oninput=()=>{let count=+slider.value;
 $('#jobsCount').textContent=count;$('#miniVMs').innerHTML=Array.from({length:8},(_,n)=>`<b class="${count>n?'on':''}">${ico('Box',22)}</b>`).join('');
 $('#estimate').textContent=count*limitsInfo.memoryMiB/1024+' GiB of guest memory · '+count*limitsInfo.vcpus+' virtual CPUs'};slider.oninput()
 }
 }
 content(0);
 $('#guideBody').onclick=e=>{let b=e.target.closest('[data-os],[data-frame],[data-mode]');if(!b)return;
 let key=Object.keys(b.dataset)[0],value=+b.dataset[key];content(value);
 $('[data-'+key+'="'+value+'"]').focus({preventScroll:true})}
}
