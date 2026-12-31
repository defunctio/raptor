# VM placement and interrupted jobs

Delegated jobs can run only in a **local QEMU Linux guest**. Placement
selects where a job may run. The backend selects the hypervisor.
A Linux guest on a Mac using HVF is local. The existing host dispatcher
processes are local too. They do not enroll machines or forward VM jobs.

Set these variables in the trusted operator environment. Leave both
unset to keep the default. Use exact lowercase values. Neither a target
nor the guest environment may supply routing settings.

| `RAPTOR_CC_VM_PLACEMENT` | `RAPTOR_CC_VM_BACKEND` | Result |
| --- | --- | --- |
| Unset or `local` | Unset or `qemu` | Apply the normal [local admission checks](agent-vm.md#check-readiness). |
| Unset or `local` | `firecracker` | Allow the [read-only inventory](agent-vm-firecracker.md). Block boot and dispatch. |
| `remote` | Any | Block before local hardware checks, credential setup, job transfer or VM launch. |
| Empty or unknown | Any | Block as invalid. |
| Unset or `local` | Empty or unknown | Block as invalid. |

This version has no remote worker service, enrollment, remote transport
or scheduler. Do not put machine addresses, identities or secrets in a
placement value. No value is interpreted as a destination. An explicit
nonlocal request cannot use the local guest as a substitute.

To verify a refusal without selecting a target, run the following in
the trusted checkout.

```sh
RAPTOR_CC_VM_PLACEMENT=remote .venv/bin/python -I -B vm/agent/doctor.py --probe --json
```

Expect exit code `2`, placement `remote`, status and boot `blocked`, no
architecture or accelerator, zero admitted slots, and skipped backend
and credential checks. The doctor contacts no worker. It uses the label
`invalid` for an unknown value and never prints that value.

## When a local connection fails

The host checks both settings again while the job progresses, including
after a queue wait, before input frames and before granting execution.
The process reads its own environment. A change in a separate shell
does not revoke an active job or erase data already transferred.

The guest acknowledges receipt of the inputs with `A`. Only the
subsequent `G` frame authorizes execution. Once the host attempts to
send `G`, a lost connection leaves execution uncertain, even if the
host has received zero output bytes. The run may have incurred charges.
Do not rerun the job to recover its result or cost. For dispatcher jobs,
use the original [settlement record](agent-vm-reconciliation.md) to
check for delayed charges. After a grant, the charge stays provisional
until the caller processes any returned usage. A refused setup has no
CLI report to process. A settled amount alone does not establish
that the job finished or its report was published.

The offline regression tests use a synthetic guest and a local dispatcher.
They check a disconnect before the grant, a placement change after input
acknowledgement, loss of the return channel at the grant and a disconnect
after output begins. Each interrupts the first accounting lookup, then
recovers the same booking twice. Real guest checks also require a clean
supervisor exit and no surviving guest group. These tests cannot establish
remote authentication, lease expiry, concurrency or cleanup on a worker.
