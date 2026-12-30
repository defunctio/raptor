const revision='abc50f3495a4a0b2a1defa3e2ce5cab5c4b4a164';
function drawBuild(){
 const kinds=['ok','warn','pending'],steps=[
 ['VM runtime','Implemented','QEMU boots a single-use Linux guest. The host limits transfers, controls the route and reaps the machine on exit.',0],
 ['Three launch paths','Implemented','Skill dispatch, per-finding review and build advice now use the shared guest launcher. The CLI runs inside the VM.',0],
 ['Guest and protocol checks','Emulated','Offline probes booted x86-64 and arm64 Linux under software emulation. A test program exercised the guest without provider credentials.',0],
 ['Integration checks','In review','The branch adds checks for report names, timestamp preservation, tool limits and simultaneous data streams. Broader regression testing is in progress.',1],
 ['Native acceptance','Unverified','KVM on Linux, HVF on macOS and a real Claude Code job with an approved provider still need separate confirmation.',2]];
 const commits=[['711e080','Disposable guest and bounded transport'],['2157e24','All three dispatch paths'],['2c8e9da','File timestamps and report collisions'],['30b889b','Concurrent output and provider traffic'],['abc50f3','Explicit tool restrictions']];
 $('#other').innerHTML=lead('Implementation snapshot · '+revision.slice(0,7),'Build status<span>.</span>','The VM launcher and its three callers are on the feature branch. This page captures the evidence at the revision shown. Follow the tracking issue for newer results.')+
 `<div class="buildView enter"><div><h3>Implementation and verification</h3>
 ${steps.map(([h,s,p,n])=>`<div class="milestone"><i class="${kinds[n]}">${ico(['Check','Activity','CircleDashed'][n],17)}</i><div class="sectiontop"><h4>${h}</h4><small class="${kinds[n]}">${s}</small></div><p>${p}</p></div>`).join('')}
 <h3>Test evidence</h3>
 ${accordion([['What the emulated boot showed','A synthetic guest ran with UID 1000 and loopback only. The host received a Unicode prompt round trip, separate output streams and a report. The probe handshake keeps this executable separate from production.','core/sandbox/tests/test_agent_vm_native.py'],
 ['How to read the regression results','The selected inventory and isolation tests recorded 959 passes. A separate shuffled run recorded 1,214 passes and 45 failures in credential migration under remapped ownership. A separate run of the full credential migration suite outside that sandbox recorded 131 passes. These are overlapping selections, so their totals cannot be combined.'],
 ['What would close the remaining gaps?','Repeat the offline probe on hardware-accelerated Linux and macOS hosts. Then verify the production image with a real CLI and a permitted model route. Confirm timeout cleanup, route restrictions and report publication.','docs/agent-vm.md']],-1)}
 </div><aside><section class="asideBox"><h3>On the fork</h3><p>defunctio / raptor</p>
 <div>${ico('GitBranch',18)}${out(github+'/tree/'+branch,branch)}</div>
 <div>${ico('CircleDot',18)}${out(issue,'Tracking issue #1')}</div>
 <div>${ico('BookOpen',18)}${docLink('docs/agent-vm.md','Operator documentation')}</div>
 </section>
 <section class="asideBox"><h3>Branch history</h3>${commits.map(([hash,label])=>`<div>${ico('GitCommitHorizontal',18)}${out(github+'/commit/'+hash,hash+' · '+label)}</div>`).join('')}</section>
 <div class="endLink"><a href="#guides/3" class="textlink">Open the verification guide ${ico('ArrowRight',16)}</a></div></aside></div>`;
}
init();
