# Signed guest images

Use this policy to require an approved Linux guest on a trusted host. Set
`RAPTOR_CC_VM_TRUSTED_SIGNERS` in the operator's launch environment, outside
project configuration. RAPTOR carries this setting into its own LLM workers
even when the caller supplies a reduced environment. Protect that
environment, the checkout, the system
OpenSSH installation, QEMU and the builder. An actor able to change the
launcher or its environment can change policy. A signature authenticates the
approved bytes. It cannot establish that the builder or its inputs were safe.

## Prepare a release

Use a fresh [production build](agent-vm.md#install) and the same host CPU
architecture on the preparation and verification machines. Keep the image,
manifest and inventory private. Use a new directory for each release. Never
stage keys or signing credentials in Docker, the checkout, the image, the
target, an output directory or an environment variable.

```sh
umask 077
export RAPTOR_CC_VM_DIR="$HOME/.config/raptor/guest-next"
vm/agent/build /absolute/path/to/linux-claude "$RAPTOR_CC_VM_DIR"
.venv/bin/python -I -B vm/agent/manifest.py
```

This creates `agent-vm.manifest.json` once. The signed bytes are compact
ASCII JSON with sorted keys, escaped non-ASCII characters and one trailing
newline. Schema 1 binds the following values.

| Field | Contents |
| --- | --- |
| `architecture`, `protocol`, `revision` | Native guest CPU, exact production wire version and full source commit |
| `sha256` | Lowercase SHA-256 digests keyed by the exact names of the kernel, initramfs, build declaration and toolkit inventory |
| `toolkit` | Complete inventory including the installed CLI digest, recipe and lockfile digests, package pins, Debian and Python versions, helper and skill file digests |

Review the source commit, CLI, recipe and resolved dependencies against
the release you intended to build. Compare the four file digests against
the trusted builder's output before approving. A previous unsigned build
without the CLI digest must be rebuilt. Probe images are ineligible.

## Sign separately

Use OpenSSH with `ssh-keygen -Y sign` and Ed25519. Transfer the reviewed
manifest to the signing station by a trusted channel. Sign only after
checking the statement. Keep the private key on that station. Supply
the path to the signing key and enter any passphrase interactively.
Disable command tracing and keep private key material out of logs.

```sh
/usr/bin/ssh-keygen -Y sign -n raptor-agent-vm-v1 -f /absolute/path/to/signing-key agent-vm.manifest.json
```

Return only `agent-vm.manifest.json.sig` to the release directory. Keep all
release files single-link, regular, readable and protected from writes by
other users. Use a private directory and the ownership rules in the
[operator guide](agent-vm.md#install).

## Provision public keys and verify

Obtain the public key through an independent trusted channel and check its
fingerprint against the operator's approved fingerprint. Install a dedicated
allowed-signers file outside the image and all target and run directories.
Use a canonical absolute path with no symlinks, a private parent directory,
and an operator or root-owned file with mode 0600. Use one line per key,
with exactly one space between fields and no comments or wildcard principals.

```text
raptor-agent-vm ssh-ed25519 <base64-public-key>
```

Set the following in the same trusted environment used for every launch.
The first command validates a release locally without starting QEMU.

```sh
export RAPTOR_CC_VM_TRUSTED_SIGNERS="$HOME/.config/raptor/trust/allowed_signers"
.venv/bin/python -I -B vm/agent/manifest.py --check
.venv/bin/python -I -B vm/agent/doctor.py --json
```

Any value, including an empty one, requires verification. A missing or
invalid signer list, missing system verifier, invalid signature, altered
artifact, incompatible protocol or wrong architecture blocks launch.
The verifier uses the fixed principal `raptor-agent-vm`, the namespace
`raptor-agent-vm-v1`, a ten-second OpenSSH timeout and a clean environment.
The host reconstructs the statement from disk, checks it byte for byte and
rechecks file identities before boot and before sending the first job frame.
Every job still requires the matching guest greeting.

An unset policy admits legacy unsigned images only when neither manifest
nor signature is present. A partially provisioned release fails closed.
Keep the policy set for all processes that must require signed images.
The diagnostic checks are local. They cannot confirm native boot or
provider access without separate acceptance tests.

## Rotate, revoke and roll back

1. Install the new public key alongside the old one using an atomic
   replacement of the signer list. Verify the next release in its own
   directory and complete readiness checks before switching the image path.
2. Stop scheduling new work on the old release. Drain active jobs before
   retiring files. Concurrent replacements can cause in-flight startup
   checks to fail. Replacing the signer list does not terminate running jobs.
3. To revoke a key, remove its line atomically, then check that its old
   releases fail verification and the approved release still passes.
4. To roll back, select a retained, compatible signed directory with
   `RAPTOR_CC_VM_DIR`, repeat both checks and restart the launcher. Keep
   verification enabled. A revoked key must remain revoked. Independently
   review and re-sign a known-good release if necessary.

The policy permits an explicitly selected older compatible release while
its signing key remains authorized. Operators requiring a minimum release
must enforce that choice in their protected deployment configuration.
