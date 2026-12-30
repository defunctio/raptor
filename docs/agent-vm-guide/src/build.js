function drawBuild(){
 const kinds=['ok','warn','pending'],steps=[
 ['Guest runtime','Merged','PR #2 landed on the fork’s main branch. A supervisor owns each guest and waits for QEMU to stop. Cleanup failure prevents report publication.',0],
 ['Three launch paths','Implemented','Skill dispatch, per-finding review and build advice use a fresh VM. A missing prerequisite blocks the job. The delegated CLI runs only in the guest.',0],
 ['Host checks','Verified','The reviewed revision passed 985 selected tests and two subtests. A separate independent review passed 156 tests. These selections overlap.',0],
 ['Offline boots','Emulated','The '+runtime.version+' checks used software emulation on x86-64 and ARM64. The ARM64 run used a minimal probe. Guest dispatch tests used a synthetic CLI and local services.',1],
 ['Production acceptance','Unverified','Linux KVM, macOS HVF and production provider access require separate evidence. The final M0 milestone tag remains open.',2]];
 const commits=[['db07b3566a56436ac65a5daa3c7c7960f51e9c9b','Retain charges on rejected replies'],['99dc002e385a537d23c054c02454a527b93d575f','Keep reports serializable'],['032711408048ce6ef02dc7225f5f2f5ab1121e54','Bound guest measurements'],['10b37dc11a3ebb96708234e43ea1d4045befa1f7','Reject failed cleanup'],[revision,'Merge reviewed isolation']];
 $('#other').innerHTML=lead('Implementation snapshot · '+revision.slice(0,7),'Build status<span>.</span>','This offline guide describes the verified merge shown above. Its walkthrough and lab are simulations. The test evidence below comes from recorded runs.')+
 `<div class="buildView enter"><div><h3>Implementation and verification</h3>
 ${steps.map(([h,s,p,n])=>`<div class="milestone"><i class="${kinds[n]}">${ico(['Check','Activity','CircleDashed'][n],17)}</i><div class="sectiontop"><h4>${h}</h4><small class="${kinds[n]}">${s}</small></div><p>${p}</p></div>`).join('')}
 <h3>Test evidence</h3>
 ${accordion([['What the emulated boot showed','A synthetic guest ran with UID 1000 and loopback only. The host received a Unicode prompt round trip, separate output streams and a report. The probe handshake keeps this executable separate from production.','core/sandbox/tests/test_agent_vm_native.py'],
 ['What happens if the worker disappears?','Four forced-termination trials on the reviewed head covered individual and group termination during startup and after the greeting. Each kept a duplicate pipe writer open. No supervisor or QEMU process survived. The longest observed shutdown was 0.289 seconds.','core/sandbox/agent_vm/supervise.py'],
 ['What did the follow-up checks cover?','After the merge, draft PR #20 at 461ed98 exercised nine fresh x86-64 guests in QEMU software emulation. They covered the three launch paths, inventory handling, denied network access, timeout and batch cancellation. All nine checks passed. No guest process group survived. See issue #6 for the separate native requirements.'],
 ['How to read the regression results','The reviewed head had one kernel-specific skip and seven deselected tests. Emulation establishes offline behavior under the tested configurations. It does not certify a native accelerator or a production account.'],
 ['What would close the remaining gaps?','Repeat the offline probe on hardware-accelerated Linux and macOS hosts. Then verify the production image with a real CLI and a permitted model route. Confirm timeout cleanup, route restrictions and report publication.','docs/agent-vm.md']],-1)}
 </div><aside><section class="asideBox"><h3>On the fork</h3><p>defunctio / raptor</p>
 <div>${ico('GitBranch',18)}${out(github+'/tree/'+revision,'Runtime at '+revision.slice(0,7))}</div>
 <div>${ico('CircleDot',18)}${out(github+'/pull/2','Merged PR #2')}</div>
 <div>${ico('CircleDot',18)}${out(github+'/issues/6','Follow-up boot checks')}</div>
 <div>${ico('BookOpen',18)}${docLink('docs/agent-vm.md','Operator documentation')}</div>
 <div>${ico('CircleDot',18)}${out(github+'/issues/5','Roadmap and evidence')}</div>
 <div>${ico('Activity',18)}${out(github+'/issues/17','Live dashboard plan')}</div>
 </section>
 <section class="asideBox"><h3>Reviewed history</h3>${commits.map(([hash,label])=>`<div>${ico('GitCommitHorizontal',18)}${out(github+'/commit/'+hash,hash.slice(0,7)+' · '+label)}</div>`).join('')}</section>
 <div class="endLink"><a href="#guides/3" class="textlink">Open the verification guide ${ico('ArrowRight',16)}</a></div></aside></div>`;
}
init();
