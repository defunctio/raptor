# Disposable VMs for delegated agents

The [offline walkthrough](agent-vm-guide/README.md) illustrates a job from
launch through teardown. Its examples use synthetic data. For a running
installation, use the readiness checks below and the optional
[read-only activity viewer](agent-vm-dashboard.md).

Each tool-enabled Claude Code job launched by RAPTOR gets a fresh Linux kernel,
a private home and a RAM filesystem. The host starts QEMU once, exchanges a
versioned handshake, copies the approved inputs and authorises a single job.
An isolated host supervisor owns QEMU and waits for it to exit. Closing
the worker's lifetime pipe stops QEMU on completion, interruption, failure
or timeout. The supervisor runs outside the worker's process group and
also checks its parent, so killing the worker or its group stops the VM.
On Linux the unprivileged machine process also requests a kernel parent-death
signal before exec. Launch fails if the request fails or if the supervisor
has already gone away. Use a standard system QEMU without file capabilities,
privilege transitions or daemonization. A supervisor failure still invalidates
the job. This additional teardown guarantee has no verified macOS equivalent.
Interrupting a review batch cancels queued reviews, closes that batch's
active VM channels and collects usage from started jobs before returning.
This also applies while the caller waits for concurrent review stages.
Run-level budget refusals stop sibling stages and prevent a fallback call.
An ordinary failure in one stage lets the other stages finish.
A missing image, unavailable accelerator or bad handshake prevents execution.
There is no host-agent fallback.

This covers the shared skill runner, per-finding reviewers and build flag
adviser. A user driving an interactive CLI controls that CLI's own subagents.
Tool-free model calls and [other subprocess sandboxes](sandbox.md) retain
their existing policies. Host sandbox profile switches cannot disable or
relax the VM requirement.

## Install

1. Use a trusted RAPTOR checkout and a trusted local Docker Buildx builder
   with Linux containers. Docker assembles the image and can be stopped
   afterwards. The builder reads selected files from the current Git commit,
   installs Debian packages and the locked Python dependencies, and includes
   the project's skills and helpers under `/opt/raptor`.
2. Install a current system QEMU. Linux needs read/write access to
   `/dev/kvm`. On macOS, use a QEMU build signed for Apple's Hypervisor
   Framework (HVF). The host and Linux guest must have the same architecture.
   RAPTOR searches `/usr/bin`, `/usr/local/bin` and `/opt/homebrew/bin` for
   `qemu-system-x86_64` or `qemu-system-aarch64`. On Debian the packages
   are `qemu-system-x86` and `qemu-system-arm`. Homebrew supplies `qemu`.
   The resolved executable must belong to the current user or root, with
   no setuid, setgid, group-write or other-write bits. Its parent
   directories follow the image ownership rules below. On macOS the
   system administrator group may also write the Homebrew prefix.
3. Obtain and verify the standalone **Linux** Claude Code executable for
   x86-64 or arm64 from your approved distribution. Supply the executable
   alone, without a settings directory, tokens, wrappers or a macOS binary.
   Keep both the build cache and the resulting image private. The image
   contains a copy of the supplied executable.
4. From the trusted checkout, choose a new directory outside any target
   or run tree. The builder refuses to replace an existing directory.

```sh
vm/agent/build /absolute/path/to/linux-claude "$HOME/.config/raptor/agent-vm"
```

The default [toolkit recipe](../vm/agent/toolkit/manifest.json) pins Python
and ripgrep. See [shared guest tools](agent-vm-toolkit.md) to add approved
packages, helpers or companion skills. Every build writes a private
`toolkit-inventory.json` beside the image. Each job boots a new copy.

To require an operator-approved release, [sign the build and provision
the signer list](agent-vm-trust.md). Set `RAPTOR_CC_VM_TRUSTED_SIGNERS`
in the trusted launch environment. This makes verification mandatory
for every delegated VM and for the optional boot check.

**Rebuild existing guest images for protocol v4.** The launcher rejects older
guests before sending job data, including credentials. Build into a fresh
directory and set `RAPTOR_CC_VM_DIR` to its
absolute path. Rebuild after updating the CLI, guest protocol, RAPTOR helpers
or guest dependencies. The kernel (`vmlinuz`) and initramfs
(`initramfs.cpio.gz`) must be ordinary single-link files. The image directory,
files and ancestors must be owned by the user or root and protected against
group and other writes. A root-owned sticky parent such as `/tmp` is allowed.
Never use images, kernels or hypervisors supplied by a target. The VM protects
the host from the agent. The image and hypervisor remain trusted components.

## Check readiness

The default placement is local and the default backend is QEMU.
[VM placement](agent-vm-placement.md) is separate from the backend.
Remote placement is unavailable. The [Firecracker prerequisite
check](agent-vm-firecracker.md) is read-only. Selecting it blocks jobs
and boot probes. Unknown and empty `RAPTOR_CC_VM_BACKEND` values also
block dispatch.

From the trusted checkout, run the doctor in the same operator environment
as the intended job. It accepts no target. The default check inspects the
native platform, QEMU executable and advertised accelerators, KVM or HVF
availability, image permissions, protocol declaration, release signature, administrative
switches, configuration migration and credential route. It sends no
provider requests, mints no credentials and starts no guest.

```sh
.venv/bin/python -I -B vm/agent/doctor.py
.venv/bin/python -I -B vm/agent/doctor.py --json
.venv/bin/python -I -B vm/agent/doctor.py --probe --json
```

Only `--probe` starts the configured production VM. It reads the version
greeting and closes the channel before sending any bytes. The supervisor
tears down that guest. This works without a provider account and never
launches the guest CLI. On an unavailable native platform the probe is
blocked. The separate [acceptance suite](#trusted-native-acceptance)
exercises dispatch with a synthetic CLI and can run in emulation.

New builds include `agent-vm.json`, a small declaration of the architecture,
protocol and source revision. Keep it alongside the kernel and initramfs.
A malformed or incompatible declaration prevents launch. Legacy images
without it require a handshake to identify the protocol and cannot meet
a signed release requirement. Only the signed manifest authenticates
the declaration and the image. Every real job still checks its own
greeting before transferring inputs. The `signature` check reports
`verified`, `not_required`, `blocked` or `skipped`.

| Exit | Meaning |
| --- | --- |
| 0 | Requested checks passed. `static_checks_passed` leaves boot untested. `boot_verified` confirms a matching greeting. |
| 1 | The requested boot, handshake or cleanup failed. Check the accelerator and rebuild a compatible image. |
| 2 | A prerequisite blocked launch. Follow the reported remediation steps. |
| 3 | Some static evidence is unavailable, such as standalone credentials resolved only at runtime or a legacy image declaration. |

The JSON output reports `boot` independently of credential readiness.
The route check inspects private socket metadata or the presence of
supported environment settings. It cannot verify a listening service,
provider permissions, credential validity, model availability or credit.
Standalone Bedrock key pairs require the optional botocore SDK at launch.
The doctor leaves this path unverified even when the pair is present.
It can check for a directly supplied Bedrock bearer without using the SDK.
No configuration values, private paths, secrets or guest messages are
included in diagnostics.

## Credentials and egress

The guest has only loopback. It cannot mount the host, use host DNS, open a
host-selected port directly or access the operator's CLI login files. A
virtio serial channel carries framed input, output and connections to one
host-selected Unix socket. The VM's loopback listener is private to that job.

### Require the dispatcher

Set `RAPTOR_CC_VM_CREDENTIAL_POLICY=dispatcher-only` in the operator's
trusted launch environment to cover skills, reviews and build advice.
The setting overrides `RAPTOR_CC_CREDENTIAL_MODE=env` and survives reduced
worker environments. Protect the parent process and its configuration.
The policy covers delegated VM credentials. To keep provider credentials
out of host workers as well, see `RAPTOR_LLM_WORKER_KEYLESS`.

1. Upgrade the dispatcher and its workers together. Use an Anthropic API
   or Bedrock route supported by the dispatcher. Start RAPTOR with the
   dispatcher available and select an explicit primary model using the
   call configuration, `RAPTOR_CC_MODEL` or `ANTHROPIC_MODEL`.
2. Set the policy and restart the launching process. Use the
   [readiness check](#check-readiness) inside the same operator environment.
   Confirm `credential_policy` is `dispatcher-only` and `credential_route`
   is `proxy`. If only the job specifies a model, the static check may
   report an unverified choice. The doctor never mints a token.
3. A job requires both private dispatcher sockets, a worker capable of
   minting a child token and a receipt confirming the model list, budget,
   request limit and expiry. Missing restrictions, a missing route or an
   older dispatcher without model confirmation block execution. Upgrade or
   repair the dispatcher before retrying.

The guest receives a short-lived child bearer, the approved model selection,
literal flags and fixed loopback endpoints. It receives no worker token,
provider key, cloud session or management socket. The dispatcher still
enforces its own model normalization and budget accounting.

### Standalone compatibility

Leaving the policy unset or explicitly choosing `allow-standalone` retains
the existing route selection below. Use this only where the operator
accepts that selected provider credentials may enter a guest. An empty or
unknown policy value blocks a launch. Changing the route on a single job
cannot relax a mandatory policy.

- With a configured RAPTOR dispatcher, the default is
  `RAPTOR_CC_CREDENTIAL_MODE=proxy`. The child receives a short-lived,
  budgeted token and can reach only the dispatcher child socket. Provider
  credentials and the token-management socket stay on the host. RAPTOR
  revokes the token before reading spend. The dispatcher waits up to five
  seconds for previously admitted requests to finish booking usage. Reviewers
  charge the larger of the dispatcher booking and the CLI's reported cost,
  including on failures and timeouts. A `pending`, `unpriced` or `unavailable`
  settlement in the skill ledger or reviewer result means the total is a
  lower bound. An unpriced request has known usage but lacks a model price.
  Failed scans, interrupted streams and missing final usage leave the
  recorded amount as a lower bound even after all requests have drained.
  Restart an older dispatcher after upgrading so it can report incomplete
  usage. Workers record each charge once, even if interrupted before the
  caller receives the result.
  The orchestration cost summary sets `cost_is_lower_bound` and counts
  `incomplete_proxy_settlements` by status, even for a zero initial charge.
  A forcibly killed worker cannot perform settlement. Its VM is still stopped.
  [Recover the charge](agent-vm-reconciliation.md) from another authenticated
  worker while the dispatcher remains available. Unrevoked tokens still expire.
  An unavailable child route or failed
  mint blocks that job. Proxy mode supports the
  Anthropic API and Bedrock routes.
- Without a dispatcher the default is `env`. A small explicit allowlist
  passes provider settings and authorisation to the guest. Use a dedicated,
  limited credential such as an Anthropic API key or a CLI OAuth token.
  **Guest processes can read any credential passed in this mode.** The
  Bedrock route receives only the selected AWS credentials. Alternate
  backends never receive the operator's first-party Anthropic keys,
  OAuth token or custom headers. The egress proxy enforces the provider
  hostname policy on port 443, even in audit mode. Configure approved gateways in
  `~/.config/raptor/cc-dispatch-proxy-hosts.json`. Guest dispatch skips
  host CLI calibration. Providers that require local profiles, keychain
  access or other host files need a compatible credential route.

The guest uses the per-call model, `RAPTOR_CC_MODEL`, or `ANTHROPIC_MODEL`,
in that order. Without a primary pin it uses the guest CLI default. Set an
explicit primary model to restrict the child token to the selected models.
A fallback or utility model alone leaves the primary unknown and the token
without a model allowlist. The provider, endpoint, time and budget limits
still apply. Proxy-mode Bedrock pins use the Mantle model spelling.

Both modes can send prompt and source data to the approved provider.
VM isolation cannot prevent prompt injection, disclosure to that provider
or malicious content in results. Review the selected inputs and treat
all returned text and reports as untrusted.

### Check the enforced mode offline

Use an isolated checkout and a fresh [probe image](#trusted-native-acceptance).
The tests create a local dispatcher with no provider keys, issue and revoke
a scoped grant, and check the credential environment inside a new guest for
each of the three launch paths. They send no model requests.

```sh
AGENT_VM_TEST_IMAGE="$probe" .venv/bin/python -I -B -m pytest -p no:cacheprovider \
  -m integration core/sandbox/tests/test_agent_vm_policy.py
```

Point `probe` at a private directory built with `vm/agent/build --probe`.
Use `AGENT_VM_TEST_ACCEL=tcg` only for a separate emulation check.

## Guest capacity

The host reserves one slot before starting a guest, including a readiness
probe. Each slot accounts for 2 vCPUs, 3072 MiB of guest RAM and 512 MiB
of QEMU overhead. RAPTOR leaves one logical CPU and 1024 MiB for the host.
The ceiling is the smaller of the CPU and memory limits, rounded down.
For example, 8 logical CPUs and 8192 MiB allow two guests. A host with
fewer than 3 logical CPUs or 4608 MiB cannot admit a guest.

Set `RAPTOR_CC_VM_MAX_GUESTS` to an integer from 1 to 256 in the operator
environment to lower the automatic ceiling. An empty or invalid setting
blocks launch. Benchmark and acceptance probes retain this setting in
their clean host environments. The doctor's JSON field `vm_slot_limit`
reports the local ceiling, including CPU affinity and visible Linux
cgroup v2 limits. It doesn't measure current availability. Choose a
lower ceiling on hosts with other heavy workloads or resource limits
the process cannot see.

Callers under one effective user sharing the same local `/tmp` coordinate
through private, empty lock files. Separate accounts and private mount
namespaces need their own budgets. Keep the queue directory in place
while jobs run. No project paths, prompts, credentials or process IDs
are written there. The operator and local filesystem must be trusted.

Up to 256 requests wait in registration order. Waiting consumes queue
space and counts against the job deadline. A full queue or unsafe queue
directory blocks admission. At the front of the queue the caller rechecks
the operator ceiling and current resource limits before taking a slot.
A stricter ceiling on an active caller also limits new admissions until it
exits. Unrelated Python forks close their copies of queue descriptors.
Review cancellation interrupts the wait before a route or guest is opened.
The VM supervisor holds the slot through teardown even if the worker dies.
The kernel releases the lock on last close and the next caller removes
abandoned markers. Completed jobs expose `vm_queue_seconds` and
`vm_slot_limit` in `sandbox_info`.

## Delegation records

Pass a fresh `AgentSpend` as `ledger` to `run_cc_agent` for each call.
After return or a handled exception, `ledger.vm_record` is a version 1
host record. It lives only in the caller's memory. Drop the reference
after use. A killed caller may leave no record. Dispatcher recovery has
its own private journal and retention rules.

Before runtime discovery, the private record leaves the placement,
runtime and protocol unset. After discovery it identifies the local
placement, runtime contract, wire protocol, accelerator,
credential policy, slot limit, declared image revision and, for a verified
release, the SHA-256 of the signed manifest covering the image and tools.
The revision alone is an unsigned claim. An absent revision means the
image had no declaration. Keep the corresponding checkout and approved
artifacts to reconstruct the environment. Provider decisions and exact
responses cannot be reproduced from this evidence.

The private input digest covers the ordered snapshot body frames with
8-byte big-endian lengths after the guest acknowledges the snapshot.
It omits file headers, paths, timestamps, command arguments, environment
and prompts. Treat this digest as private because it permits comparisons
against known inputs. Byte totals count sent file bodies and accepted
stdout, stderr and report bodies. Network traffic and framing are excluded.
Phase durations use the host monotonic clock in nanoseconds. Cleanup stays
unconfirmed unless the supervisor exits successfully. Settlement records
the state at return. A reviewer awaiting CLI accounting shows an incomplete
status even if the dispatcher has finished. After processing the JSON
envelope or streaming JSON result,
call `ledger.reconcile(reported_usd)` or `ledger.reconcile()` when there
was no additional charge. Plain-text calls need no report acknowledgement.
The original run record stays unchanged. Use the separate recovery command
for later updates.

Use `core.sandbox.agent_vm.records.export(ledger.vm_record)` to produce
the redacted subset, also available on a completed delegation as
`result.sandbox_info["vm_record"]`. It excludes hashes, revision, paths,
job IDs and free text. Neither view includes the original prompts, files,
responses or tokens. Review sizes and timings before sharing. If retained,
write only the subset to a private file (mode 0600 in a 0700 directory)
and delete it when the investigation ends. The host creates no activity
files by default. The [local VM viewer](agent-vm-dashboard.md) has its
own opt-in, limited history and separate read-only access.

## Data and limits

- The guest runs the CLI as UID 1000 with no supplementary groups and
  `no_new_privs`. The call timeout includes queueing, startup and transfer.
  Production waits at most 60 seconds for the guest handshake, subject to
  the call's remaining time.
- A read-only snapshot preserves absolute paths and file modification times
  for the target and declared context directories. For a single-file target,
  the VM creates its parent directory and receives only that file. A nested
  run with a `.raptor-run.json` record needs an explicit context grant.
  The host checks RAPTOR config and signing-key locations and protected
  file identities. It skips links, special files, other devices, reserved
  host evidence, common credential and settings directories, VCS metadata
  and `.env*`. Even when a prior run is explicitly granted, its `.audit`
  directory, legacy sandbox logs and triage reports remain on the host.
  This filter cannot identify secrets embedded in arbitrary source files.
  Keep private material outside all submitted trees. Paths colliding with
  guest system directories are refused. A writable run directory cannot
  contain the target or a read-only context root. Empty directories may
  be absent.
- For a project run's standard `checklist.json` link to `../checklist.json`,
  the host verifies the project and run directory independently, then reads
  only the project's inventory through pinned descriptors. It checks the
  inventory frame and any shard digests and stages a regular read-only file
  with the original document or index timestamp. Both the combined source
  and the staged document must fit the 32 MiB file limit. The project slot
  stays on the host, even when initially empty. Rebuilding it in the guest
  cannot change the host inventory. Validation handoffs name the staged
  file under the prior run directory. Host inventory locks stay behind.
- For a new standalone validation run, the host can reuse a fresh,
  authenticated inventory from a sibling run for the same target. Otherwise
  it runs the bounded checklist builder. If that fails, the host warns
  that its inventory is unavailable. The agent can still produce reports.
  Inventories written in the guest use a separate signing context and
  remain inside that VM.
- Snapshot limits are 512 MiB total, 32 MiB per file, 150,000 entries and
  64 directory levels. Job metadata and prompts share an 8 MiB limit.
  Stdout and stderr each have a 16 MiB cap. At most 32 proxy streams can
  be open at once. Host-side limits apply even to a compromised guest.
- Read-only jobs get ephemeral scratch space. Only a skill job can return
  new report files from its run directory after a successful exit. Accepted
  suffixes are `.json`, `.jsonl`, `.md`, `.txt` and `.csv`. The host accepts
  at most 4,096 files and 64 MiB total with a 32 MiB per-file cap. It rejects
  hidden or unsafe paths, writes into existing subdirectories, overwrites,
  case or Unicode aliases and reserved evidence names. The host assigns
  file modes.
  An empty, read-only guest mount over the run record tells helpers that the
  parent owns the run lifecycle. The guest omits activity summaries and
  other host evidence from report export. The host independently rejects
  attempts to publish those files or write any inventory slot.
- Host syscall audit tools cannot trace the guest CLI. The host observes
  proxy events, exit status, captured streams and declared reports.

## Offline acceptance check

For generated input transfer, startup and concurrent stream measurements,
see [the offline transport benchmark](agent-vm-benchmark.md).
The [single-use boot experiment](agent-vm-prewarm.md) separately checks
idle cost, invalidation and scratch isolation. Delegated jobs still start cold.
The [snapshot reuse evaluation](agent-vm-incremental-inputs.md) checks
generated views against the full transfer required by a fresh guest.

The probe uses a synthetic CLI. For a separately approved production
check, see the [manual provider checklist](agent-vm-provider-check.md).
Its worksheet tool runs offline and cannot start a VM or contact a provider.

### Trusted native acceptance

Use a fresh, disposable, single-user host for each platform. Review the
revision first and obtain its full 40-character commit ID independently.
Check out that exact revision on the disposable host. Never run public PR
code on a privileged runner. The command refuses GitHub Actions jobs,
including PR events. No workflow schedules this check. The commit argument
detects accidental drift. It cannot establish that the code itself is safe.

Use a clean checkout, a trusted local Docker Buildx builder, a matching
system QEMU and the project's locked development environment
(`uv sync --frozen --group dev`). Start without provider credentials or
private source files on the runner. Allow package downloads for the build
or use a trusted warm cache. Guest checks need no model or provider account.
On macOS run natively, outside Rosetta. On Linux grant the runner access
to KVM. Set `REVIEWED_COMMIT` to the previously verified SHA, then run
the same command on both hosts.

```sh
.venv/bin/python -I -B vm/agent/acceptance.py --trusted-commit "$REVIEWED_COMMIT"
```

This builds a full native-architecture protocol v4 probe in a private
temporary directory and runs nine disposable guests. The tests verify three
inventory layouts, file isolation, a denied connection, skill dispatch,
per-finding review, build advice, timeout and batch interruption. The
synthetic CLI exercises each route without a model request. The launcher
selects a single accelerator with no fallback. A successful probe handshake
confirms the boot. Each test waits for the supervisor and checks that its
private process group has no surviving members.

Only share the one-line JSON summary on the tracking issue. Keep the image,
temporary files, console logs and raw test reports private. Destroy the
runner after the check. Exit 0 requires every case to pass and zero
surviving guest groups. Exit 1 means a failed build, check or evidence
collection. Exit 2 indicates an unavailable prerequisite for a valid
invocation. Exit 3 refuses an unverified checkout or a changed revision.
Unknown cleanup evidence is `null`. Skipped cases cannot pass.

For a separate software-emulation result, append `--emulated`. In this
mode only, `--tcg-qemu /absolute/path/to/qemu-system-ARCH` can select a
trusted local test executable. A TCG pass supplies no KVM or HVF evidence.
Record each native platform as outstanding until its own summary reports
the matching accelerator and tested revision.

### Individual probe tests

Build the separate probe image to exercise a real boot, read restrictions,
the inventory reader and writer, a local echo service, a denied proxy request,
batch interruption and timeout cleanup. This
uses a synthetic executable with a distinct handshake. It makes no model
requests. Production refuses a probe image.

```sh
vm/agent/build --probe "$HOME/.config/raptor/agent-vm-probe"
AGENT_VM_TEST_IMAGE="$HOME/.config/raptor/agent-vm-probe" \
  uv run pytest -m integration core/sandbox/tests/test_agent_vm_native.py
```

With no hardware acceleration, set `AGENT_VM_TEST_ACCEL=tcg` **for the
test command only**. The probe allows up to three minutes for an emulated
boot. The production launcher only selects KVM or HVF. The fast admission,
transport and publication tests run without an installed image or hypervisor.

```sh
uv run pytest core/sandbox/tests/test_agent_vm*.py
```
