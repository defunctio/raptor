"""Keep mandatory dispatch tied to one authorized, host-built guest environment."""

from __future__ import annotations

import os
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from core.config.agent_vm import BACKEND, PLACEMENT
from core.sandbox.errors import SandboxSetupError

POLICY = "RAPTOR_CC_VM_CREDENTIAL_POLICY"


def required() -> bool:
    mode = os.environ.get(POLICY, "allow-standalone")
    if mode not in {"allow-standalone", "dispatcher-only"}:
        raise SandboxSetupError("Invalid VM credential policy. Choose dispatcher-only or allow-standalone.")
    return mode == "dispatcher-only"


@dataclass(frozen=True, repr=False)
class _Admission:
    child: Path
    env: dict[str, str]


_active: ContextVar[_Admission | None] = ContextVar("vm_dispatch_admission", default=None)


@contextmanager
def admitted(child: Path, env: dict[str, str]) -> Iterator[None]:
    """Bind the validated mint to this call, independent of other workers."""
    reset = _active.set(_Admission(child, env.copy()))
    try:
        yield
    finally:
        _active.reset(reset)


def checked_environment(
    child: Path | None, env: dict[str, str], proxy_hosts: Sequence[str],
) -> dict[str, str]:
    """A direct backend call must not select provider credentials under mandatory policy."""
    # Never let a guest environment select a destination or carry a host
    # routing setting. Retain the checked copy throughout input preparation.
    env = env.copy()
    if PLACEMENT in env or BACKEND in env:
        raise SandboxSetupError("VM placement and backend are host-only settings")
    scoped = _active.get()
    if required() or scoped is not None:
        if scoped is None or child != scoped.child or proxy_hosts or env != scoped.env:
            raise SandboxSetupError("Agent VM requires a scoped dispatcher launch")
        return scoped.env.copy()
    return env
