# Local VM activity

The viewer shows redacted host measurements for [disposable agent VMs](agent-vm.md).
It has no controls for dispatch, cancellation, settlement or retries.
For generated examples without a VM or a server, open the separate
[offline walkthrough](agent-vm-guide/README.md). No demo rows appear in the viewer.

## Start and stop

1. In the host environment that will start the delegated work, opt in before
   the workers start. Use a trusted account with a private local home directory.

   ```sh
   export RAPTOR_CC_VM_ACTIVITY=1
   ```

2. From the same account and home, in another terminal in the trusted checkout,
   start the viewer. The reader does not need the opt-in variable or a provider
   account.

   ```sh
   .venv/bin/python -I -B vm/agent/dashboard.py
   ```

3. Open the full private link printed in that terminal on the same machine.
   Keep the link out of screenshots, shared terminals, logs and browser sync.
   The server binds only to IPv4 loopback on an automatically selected port.
   If a specific free port is necessary, supply `--port` with a value from
   1024 through 65535. Do not expose the viewer with a reverse proxy,
   tunnel or public preview.
4. Press Ctrl+C in the viewer terminal to stop serving. This leaves guests
   alone. Unset `RAPTOR_CC_VM_ACTIVITY` before launching subsequent work to
   disable publishing. Existing workers retain their original environment.

A fresh viewer uses a new random viewing key and new guest labels. The browser
reads the fragment of the startup link, clears it and keeps the key only in page
memory. A full reload requires reopening the link. A temporary connection loss
keeps the last sample visible with an offline warning and retries automatically.
An expired link clears the display. Disable untrusted extensions on the local
browser. The viewer assumes a trusted OS account, local filesystem and browser.

## Read the display

- **Active guests** include boot, transfer, execution and teardown. Each
  reservation lasts until the supervisor finishes. The UI samples transitions,
  so very short phases can pass between refreshes. The lifecycle panel retains
  measured durations, including cleanup. Queued and settling jobs have no
  displayed allocation. CPU and memory figures describe guest reservations.
  They do not measure current CPU use, resident memory or QEMU overhead.
- **Transfers** count file bodies sent and stdout, stderr and report bodies
  accepted by the host. The rates are averages over the transfer and running
  phases respectively. They exclude prompts, frame headers and provider
  traffic. A dash means that a measurement is unavailable.
- **Known spend** counts each reported job once. An incomplete dispatcher
  settlement contributes its highest known lower bound. The ≥ sign also
  indicates missing amounts or a partial view. Requests reflect the initial
  dispatcher measurement. Standalone jobs have no dispatcher measurement.
  A separate [accounting recovery](agent-vm.md#credentials-and-egress) can
  change a stopped job's cost. The viewer only reads existing local totals.
- **Attention** includes interrupted or failed jobs, stale writers, unconfirmed
  cleanup and incomplete final accounting. A live writer may have no new bytes
  for some time. Its elapsed time continues. An unfinished sample whose writer
  has disappeared is stale. The viewer freezes the last observation and makes
  no inference about whether the guest was reaped.
- The summary covers the retained rows across all filters. Choose a guest to
  see its lifecycle. Tab reaches the controls and rows. Within the list, use
  the arrow keys, Home or End to move selection, then Enter to open details.
  On narrow screens, **Back to list** returns to the selected row. The page
  respects the system's reduced-motion setting. **Pause** freezes refreshes
  in this tab. **Refresh** fetches one new sample, including while paused.

## Privacy, retention and failure behavior

Only the exact value `1` enables publishing. A host worker publishes one
replaceable schema 1 sample per job under `~/.config/raptor/vm-activity`.
The directory is private (0700) and the files are user-only (0600).
It is excluded from guest snapshots. Samples contain fixed phase, status,
accelerator and policy values, numeric timings, byte and resource counts and
observed accounting. They exclude input hashes, commands, prompts, credentials,
paths, reports, raw responses and provider traffic.

A private filename uses the existing one-way booking handle when available,
or a random value for jobs without a booking. The browser gets a different
label derived for the current viewer session. The reader uses only matching
opted-in bookings for late accounting. It never enumerates unrelated charges,
mints credentials or calls a provider. It serves a fixed set of local assets
and one same-origin, key-protected read endpoint. No access log, cookies,
third-party scripts or analytics are used.

The writer updates on phase changes and samples progress at most twice a
second. It holds an advisory lock on the latest atomic sample until completion.
Kernel release of the lock also signals a lost writer. Use storage with
local POSIX file-lock and rename semantics. The viewer polls every 1.5 seconds,
prioritizes live rows and displays up to 512 jobs. Inactive samples age out
of the display after 24 hours. Each new opted-in writer attempts to prune
expired and excess inactive samples. Concurrent publications can temporarily
exceed the display limit. If there are no new jobs, expired files may remain
on disk. For immediate removal, stop publishing, let active workers finish,
then remove only the activity directory. The separate settlement journal has
its own lifetime.

An unreadable or unsafe directory, an invalid file or a busy store can leave
gaps. Check the status and warnings in the viewer. Activity is best effort.
A missing row cannot establish that a job never ran. The dashboard is neither
a complete billing ledger nor proof of host cleanup. Keep the operator's normal
cost controls and supervisor checks in place.

## Verify with synthetic data

Run the host checks from the project root. They create isolated directories
and loopback fixtures without external services.

```sh
.venv/bin/python -m pytest -q -m 'not integration' \
  core/sandbox/tests/test_agent_vm_activity.py \
  core/sandbox/tests/test_agent_vm_dashboard.py
node vm/agent/dashboard_assets/check.cjs
```

The browser test uses the guide's Playwright environment and a local Chromium
binary. Set `CHROMIUM_BIN` if the binary is outside the default location.
It intercepts all page requests with offline synthetic fixtures. For local
layout inspection, set `VM_DASHBOARD_SHOTS` to an existing private output
directory. Keep screenshots and logs out of commits.

To verify a real guest, use only the [offline probe image](agent-vm.md#individual-probe-tests)
with the toolkit installed. Set `AGENT_VM_TEST_IMAGE` to its directory, then run

```sh
.venv/bin/python -I -B -m pytest -p no:cacheprovider -m integration \
  core/sandbox/tests/test_agent_vm_activity.py
```

The probe requires a distinct greeting. It checks a local dispatcher, phase
transitions, redaction, byte counts, settlement and teardown without a
provider call. Software emulation evidence must be reported separately from
KVM and HVF results.
