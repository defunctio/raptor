# Firecracker prerequisite check

This branch still runs delegated jobs only in the existing local QEMU
Linux guest. The Firecracker option is a read-only diagnostic and a
dispatch refusal. It has no launch path, worker service or guest transport.

## Operator selection

Leave `RAPTOR_CC_VM_BACKEND` unset or set it to exactly `qemu` to retain
the current behavior. The exact value `firecracker` requests the
prerequisite check in the doctor and **blocks every delegated VM job**.
Empty, padded, mixed-case and unknown values also block dispatch.
A reduced worker environment preserves the operator setting. Do not set
it in a project, target, prompt or guest.

From a trusted checkout, inspect the host without changing the setting
for future shells. Use the default [local placement](agent-vm-placement.md).
A nonlocal selection stops before any local inventory.

```sh
RAPTOR_CC_VM_BACKEND=firecracker .venv/bin/python -I -B vm/agent/doctor.py --json
```

Expect exit code `2`, status `blocked`, zero admitted slots and skipped
credential checks. With `--probe`, the boot result is also `blocked`. The
doctor skips QEMU, the image and the provider route. It never executes a
candidate binary, opens KVM or contacts another machine for these checks.

| Check | Meaning |
| --- | --- |
| `platform` | Only x86-64 and arm64 Linux are candidates. Other hosts skip the remaining checks. |
| `kvm_device` | `accessible` indicates a character device with apparent read and write access. Device identity, KVM API support and usable virtualization remain unverified. |
| `firecracker`, `jailer` | `header_matches` means a candidate file passed an ownership and mode screen and its first 64 bytes match the expected ELF class, byte order, type and architecture. |
| `backend` | Always `blocked` for this request, even when every other check looks promising. |

The binary checks look in `/usr/bin` and `/usr/local/bin` in that order,
ignoring the search path. The first present candidate must pass. Links,
unsafe parents, non-regular files and set-ID or group/world-writable
executables fail the screen. A matching header proves neither provenance
nor compatibility. A diagnostic cannot approve installation or execution.

## Isolation boundaries

An unsupported request fails before model selection or credential setup.
The local runner checks again after queuing, at launch, before each input
frame and before granting execution. A change can stop later transfers,
but cannot retract bytes already sent or revoke a job already authorized.
The private run record leaves the runtime and protocol unset when
admission fails before runtime discovery. Public metrics omit both.

Keep the issue open until a trusted, disposable Linux/KVM host can verify
the actual boot, confinement, resource limits and cleanup of a fresh
guest. QEMU results under software emulation give no Firecracker or remote
worker assurance. No backend selection authorizes placement on a worker.
