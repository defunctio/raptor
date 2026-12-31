# Single-use boot experiment

**Decision for [#18](https://github.com/defunctio/raptor/issues/18) — keep cold starts.**
An unused guest can move boot time ahead of a request. It still consumes a
slot while it waits. On a host with room for one VM, a speculative boot can
occupy all available capacity. A ready guest also creates a period in which
its image or policy can change. Keep this test outside the delegated runner.
There is no preboot service, dispatch switch, shared writable layer or way
to give the experiment a job.

## Reproduce the comparison

Use a disposable Linux host, a clean reviewed checkout and the prerequisites
for the [offline transport benchmark](agent-vm-benchmark.md). The host needs
procfs and `/usr/bin/ps` from procps. Independently verify the exact commit
and use that full SHA as `revision`. The command builds a new probe image
from the checkout. Only the build may need package repositories.

```sh
umask 077
.venv/bin/python -I -B vm/agent/prewarm_check.py --trusted-commit "$revision" --repetitions 5
.venv/bin/python -I -B vm/agent/prewarm_check.py --trusted-commit "$revision" --repetitions 5 --emulated
```

Choose one command for the hardware available. Native mode requires KVM.
Emulation requires an explicit `--emulated` and optionally accepts
`--tcg-qemu` with an operator-verified test binary. Never combine these
results. The test refuses GitHub Actions, dirty checkouts and revision
mismatches under the same rules as the benchmark. It has no live model client,
provider, user image, project input, dispatcher or network peer.

## What a successful run checks

Each repetition uses two fresh supervised QEMU processes. Alternate the
order of cold and idle boots to reduce ordering effects. Four additional
boots cover cancellation, policy change, expiry and image invalidation.
The host limits the test to a single slot and reserves it before launch.
It keeps the slot through teardown and confirms supervisor success and
the absence of the guest process group before beginning the next trial.

1. Require the separate probe greeting within the ordinary 60-second
   handshake budget, even in emulation. No payload crosses the channel
   while waiting for a request. A cold request arrives before reservation.
   An idle request arrives after a three-second hold and the second
   resource sample. Cap idle time at five seconds and require assignment
   within the original boot deadline. Guest init also retains its own
   90-second alarm before receiving a job.
2. During the hold and immediately before assignment, check cancellation,
   the dispatcher-only policy, the one-slot limit, the image seal and the
   channel. The test pins the kernel, initrd, declaration, emulator and a
   private generation marker. Invalidation changes that marker. Separate
   host tests replace each pinned binary and the declaration. This seal
   checks file identity in a private test build. Production image signing
   has its own [trust policy](agent-vm-trust.md).
3. For each unused discard, tear down without a job frame. For each
   assignment send only the fixed probe with an empty environment and no
   grants. The unprivileged probe uses exclusive creation to verify that
   the same names are free in its home, work directory and temporary
   directory. It returns an ephemeral kernel boot identity. The host
   compares identities in memory, rejects duplicates and accepts only a
   fixed reply and a successful terminal frame. It never opens a route.
4. End the boot after that single result. The next guest gets a fresh RAM
   filesystem and a separate process address space. No snapshots, memory
   templates, disks, devices for sharing host files or guest processes
   survive between assignments. This evidence checks process lifetime,
   kernel identity and visible scratch state. It cannot certify physical
   memory erasure or isolation from the host kernel or hypervisor.

Linux also arms a parent-death signal in the machine process. The lifetime
tests separately stop an unresponsive stand-in's supervisor while the
worker keeps its channel open. The host still rejects an abnormal exit.
A successful test here does not establish macOS supervisor-loss behavior.

## Read the evidence

Standard output holds a JSON summary. The command reports a complete result
only after every trial passes. Failure, unavailable prerequisites and refused
admission exit with codes 1, 2 and 3. Progress on standard error contains
only trial labels. Never publish boot identifiers, file names from a local
project, raw output or the image.

| Metric | Interpretation |
| --- | --- |
| `queue_ms`, `boot_ms` | Capacity wait and time from supervisor launch to the full greeting |
| `request_to_assignment_ms` | Request until the host commits to its only assignment, including cold queue time |
| `request_to_result_ms` | Request until the complete, validated fixed result |
| `start_to_result_ms` | Supervisor launch until that result, including speculative boot and idle time |
| `slot_ms`, `teardown_ms` | Time holding capacity after admission and time from the terminal frame through cleanup |
| `preassignment_ms` | Greeting until assignment, including validation and sampling overhead |
| `idle_cpu_ms`, `sample_ms` | Change in user and system CPU ticks of the same QEMU child during the measured wall interval, converted to milliseconds |
| `idle_rss_mib` | QEMU resident memory at the end of the hold, separate from the configured RAM reservation |

Interpret the median and nearest-rank p95 per mode. With a small number
of repetitions the p95 can be the maximum. The comparison conditions on
a request arriving before expiry. It provides no demand forecast, hit
rate, queue fairness measurement under load or live provider latency.
See [the issue](https://github.com/defunctio/raptor/issues/18) for measured
results and the tested commit.

Revisit the decision only with representative native timings, evidence
that unused boots do not delay real admissions, and verified cancellation,
revocation and supervisor-loss behavior on every proposed host platform.
Keep the missing checks open in [the roadmap](https://github.com/defunctio/raptor/issues/5).
