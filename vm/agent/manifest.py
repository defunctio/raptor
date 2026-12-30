"""Prepare or verify an operator-signed release on the target architecture."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.config import agent_vm_trust as trust
from core.config.agent_vm import AgentVM


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="require a valid signature and trusted signer list")
    options = parser.parse_args()
    try:
        _, machine, _ = AgentVM.host_platform()
        kernel, _ = AgentVM.image_files()
        image = kernel.parent
        if options.check:
            if trust.verify(image, machine) is None:
                raise ValueError
            print("Verified signed VM release")
        else:
            if os.path.lexists(image / trust.SIGNATURE):
                raise ValueError
            seen: dict[Path, trust.Fingerprint] = {}
            statement = trust.manifest(image, machine, seen)
            trust.ImageSeal(tuple(seen.items())).check()
            # Exclusive creation keeps existing releases immutable. No
            # private key is needed or accepted anywhere in this command.
            filename = image / trust.MANIFEST
            with os.fdopen(os.open(filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
                file.write(statement)
            print("Prepared unsigned VM manifest for operator review")
    except (OSError, ValueError, RuntimeError):
        print("Cannot prepare or verify this VM release. See docs/agent-vm-trust.md.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
