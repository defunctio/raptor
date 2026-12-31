# Shared tools in a disposable guest

Use a single reviewed recipe for every skill on a workstation. The builder
selects files once. Each invocation boots from the same private kernel and
initramfs with a fresh home and scratch space. No tool installation or
writable disk is shared between jobs.

## Build a private image

Start with the [VM prerequisites](agent-vm.md#install) and an independently
reviewed Git revision. The builder reads its source and the default
[schema 1 manifest](../vm/agent/toolkit/manifest.json) from that commit.
To use your own recipe, copy the manifest into a new, private directory
outside the checkout and any target. Use trusted parents and an operator
or root-owned directory. Keep the recipe, dependencies, image, inventory
and local builder cache private. Any file selected for installation can
be read by a guest. Never include credentials, private configuration or
user data.

```sh
umask 077
recipe="$HOME/.config/raptor/guest-tools"
mkdir -p "$recipe"
git show HEAD:vm/agent/toolkit/manifest.json > "$recipe/manifest.json"
# Review the pins and add approved materials before building.
vm/agent/build --toolkit "$recipe" /absolute/path/to/linux-claude "$HOME/.config/raptor/agent-vm-next"
```

The manifest has four required keys. The schema number is the integer
`1`. Omit unused entries inside the three maps, keeping the maps themselves.

| Map | Entry | Source |
| --- | --- | --- |
| `packages` | Debian package name mapped to exact `x86_64` and `aarch64` versions | Signed distribution repositories in the trusted builder. Keep `python3` and `ripgrep`. |
| `helpers` | Helper name mapped to separate `x86_64` and `aarch64` SHA-256 digests | `helpers/<architecture>/<name>`, a standalone Linux ELF for the selected guest CPU |
| `skills` | Skill name mapped to file names and their SHA-256 digests | `skills/<name>/SKILL.md` and optional sibling `.md`, `.txt` or `.json` UTF-8 files |

Use lowercase hexadecimal hashes of the exact reviewed bytes. A hash
checks identity. Establish provenance and inspect contents separately.
Use short lowercase names beginning with a letter, followed by letters,
digits, hyphens or underscores. Keep each map to 64 entries or fewer,
each helper at or below 64 MiB, each skill file and the manifest at or
below 1 MiB, and selected files at or below 128 MiB in total. The builder
refuses links, writable shared files and missing or mismatched pins. Only
the current CPU's selected binaries and listed skill files enter the build
context from the recipe directory. Test any shared libraries a helper
needs inside the image. The guest only includes the runtime tree.

The committed recipe is extracted with private permissions even when the
builder runs as root. External recipes must already meet the permission
checks. The first APT install requests the selected versions, including
a matching `python3-venv` by default. The builder checks installed versions
again before writing the inventory. If the base image already contains a
newer package, the build refuses to downgrade it. Review a compatible
base and recipe together before retrying.

## Discover tools within existing permissions

Skill jobs already have a read grant to `$RAPTOR_DIR` in the guest.
Read `$RAPTOR_DIR/toolkit/inventory.json` to find available components.
Use `$RAPTOR_DIR/toolkit/skills/<name>/SKILL.md` for companion material
and absolute paths under `$RAPTOR_DIR/toolkit/bin` for approved helpers.
The builder keeps those helpers off the search path so they cannot replace
an existing command. Companion files are inert until a permitted skill
uses them. No host files or tool grants are added by the manifest.

Installation gives no permission to run a program. A read-only reviewer
keeps its existing tool and directory limits. Host trust checks, approval,
proxy destinations, credential selection and exported report rules are
unchanged. Do not install a tool that relies on a host mount, privileged
mode or direct networking.

## Check two boots without credentials

From a clean, trusted checkout on a disposable host, run the following
commands with the repository's test dependencies installed. The example
creates two small text fixtures. The probe CLI checks the inventory, file
hashes, executable discovery, the read grant and exclusive creation of the
same home and temporary markers in two consecutive guests. The host checks
the returned recipe digest, report filtering and process cleanup per boot.

```sh
umask 077
work=$(mktemp -d)
.venv/bin/python -I -B vm/agent/toolkit.py example "$work/recipe"
vm/agent/build --toolkit "$work/recipe" --probe "$work/probe"
AGENT_VM_TEST_IMAGE="$work/probe" .venv/bin/python -I -B -m pytest -p no:cacheprovider \
  -m integration core/sandbox/tests/test_agent_vm_toolkit_guests.py
```

Keep the two tests sequential. For a separate software emulation run,
set `AGENT_VM_TEST_ACCEL=tcg`. Use the same host CPU as the image. The
probe image has its own protocol and cannot run production jobs. Dispose
of the private test directory after verification.

## Upgrade and roll back

1. Review package versions and helper provenance for both Linux x86-64
   (Debian amd64) and Linux arm64 (Debian arm64). Update both entries
   together. If a pin disappears, review a replacement before rebuilding.
   A changed default recipe requires a new trusted commit.
2. Build into a new private directory on each architecture. Compare the
   two inventories against their previous versions. Each lists the recipe
   digest, selected pins, installed Debian packages in the builder, locked
   Python environment, CLI digest and lockfile digest. The package list includes
   build dependencies and allows transitive changes to be reviewed.
   The manifest directly pins selected packages. It does not freeze the
   Debian repository or authenticate the complete image. For a signed
   deployment, [review and sign the new release](agent-vm-trust.md).
3. Check the probe fixtures on each host. Verify the production image
   with the [readiness check](agent-vm.md#check-readiness) and the normal
   approval process. Set `RAPTOR_CC_VM_DIR` to the verified directory.
   Keep the previous compatible image available for rollback. Never
   replace files in a directory used by running jobs.
