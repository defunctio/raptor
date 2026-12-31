"""Private, per-operator VM metadata kept outside guest snapshots."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Literal


def private_directory(
    name: Literal["vm-activity", "vm-settlements"], *, create: bool,
) -> Path:
    """Readers require an existing tree. Never follow a user directory link."""
    home = Path.home()
    if name not in ("vm-activity", "vm-settlements") or not home.is_absolute() or home == Path("/"):
        raise ValueError("Invalid VM state location")
    path = home
    for component in (None, ".config", "raptor", name):
        if component:
            path /= component
            if create:
                path.mkdir(mode=0o700, exist_ok=True)
        info = path.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & (0o077 if component == name else 0o022)):
            raise ValueError("Unsafe VM state directory")
    return path
