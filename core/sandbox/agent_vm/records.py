"""Allowlisted host evidence for one synchronous delegation. Never persist by default."""

from __future__ import annotations

import hashlib
import subprocess
import time
from concurrent.futures import CancelledError
from contextvars import ContextVar
from functools import wraps

from core.llm.budget_errors import LLMBudgetExceededError
from core.sandbox.errors import AgentVMExecutionError, SandboxSetupError

from . import activity, capacity, protocol

PHASES = ("admission", "queued", "booting", "transfer", "running", "cleanup", "settling")
_STATES = ("standalone", "unavailable", "pending", "unpriced", "settled", "not_started")
_REASONS = ("completed", "nonzero", "timeout", "cancelled", "budget_stop", "setup_error", "execution_error", "failed")


class Trace:
    def __init__(self) -> None:
        self.started = time.monotonic_ns()
        self.phase = "admission"
        self.elapsed = dict.fromkeys(PHASES, 0)
        self.inputs = hashlib.sha256()
        self.input_bytes = self.output_bytes = self.slots = 0
        self.transferred = self.cancelled = False
        self.cleanup = "not_started"
        self.settlement = "not_started"
        self.accelerator = "unknown"
        self.runtime: str | None = None
        self.policy = "unknown"
        self.revision: str | None = None
        self.manifest: str | None = None
        self.feed = activity.publisher()

    def move(self, phase: str) -> None:
        now = time.monotonic_ns()
        self.elapsed[self.phase] += now - self.started
        self.phase = phase
        self.started = now
        # Keep all optional I/O out of the supervisor shutdown path.
        if self.feed and phase != "cleanup":
            self.feed.update(self)

    def sent(self, tag: bytes, data: bytes) -> None:
        # Hash only successfully transferred, length-delimited file bodies.
        # J carries the prompt and credentials. F includes host paths.
        if tag == b"B":
            self.inputs.update(len(data).to_bytes(8, "big"))
            self.inputs.update(data)
            self.input_bytes += len(data)
            if self.feed:
                self.feed.update(self, progress=True)

    def received(self, length: int) -> None:
        self.output_bytes += length
        if self.feed:
            self.feed.update(self, progress=True)

    def measurements(self, now: int, reason: str | None) -> dict:
        durations = self.elapsed.copy()
        durations[self.phase] += now - self.started
        return {
            "schema": 1,
            "accelerator": self.accelerator, "credential_policy": self.policy,
            "input_bytes": self.input_bytes, "output_bytes": self.output_bytes,
            "vcpus": capacity.VCPUS, "guest_mib": capacity.GUEST_MIB, "slot_limit": self.slots,
            "durations_ns": durations, "exit_reason": reason, "cleanup": self.cleanup,
            "settlement": self.settlement if self.settlement in _STATES else "unavailable",
        }

    def finish(self, reason: str) -> dict:
        record = self.measurements(time.monotonic_ns(), reason)
        if self.feed:
            self.feed.update(self, final=record)
        return {
            **record, "runtime": self.runtime,
            "placement": "local" if self.runtime is not None else None,
            "protocol": protocol.VERSION.decode("ascii") if self.runtime is not None else None,
            "image_revision": self.revision, "signed_manifest_sha256": self.manifest,
            "input_sha256": self.inputs.hexdigest() if self.transferred else None,
        }


_active: ContextVar[Trace | None] = ContextVar("vm_trace", default=None)


def current() -> Trace | None:
    return _active.get()


def export(record: dict) -> dict:
    """Rebuild a public subset. Never forward extensions, paths, hashes or IDs."""
    return project(record, in_progress=False)


def project(record: dict, *, in_progress: bool) -> dict:
    """The same typed allowlist protects active snapshots and completed exports."""
    def number(value: object) -> int:
        if type(value) is not int or not 0 <= value < 2**63:
            raise ValueError("Invalid VM metric")
        return value

    if number(record["schema"]) != 1:
        raise ValueError("Unsupported VM record")
    result: dict = {"schema": 1}
    for name, choices in (
        ("accelerator", ("kvm", "hvf", "tcg", "unknown")),
        ("credential_policy", ("dispatcher-only", "allow-standalone", "unknown")),
        ("cleanup", ("not_started", "unconfirmed", "reaped")),
        ("settlement", _STATES),
    ):
        value = record[name]
        if type(value) is not str or value not in choices:
            raise ValueError("Invalid VM status")
        result[name] = value
    reason = record["exit_reason"]
    valid = reason is None if in_progress else type(reason) is str and reason in _REASONS
    if not valid:
        raise ValueError("Invalid VM exit reason")
    result["exit_reason"] = reason
    for key in ("input_bytes", "output_bytes", "vcpus", "guest_mib", "slot_limit"):
        result[key] = number(record[key])
    result["durations_ns"] = {name: number(record["durations_ns"][name]) for name in PHASES}
    return result


def capture(dispatch):
    """Wrap credential setup, the entire guest lifetime and final settlement."""
    @wraps(dispatch)
    def run(*args, **kwargs):
        trace = Trace()
        token = _active.set(trace)
        reason = "failed"
        result = None
        try:
            result = dispatch(*args, **kwargs)
            reason = "nonzero" if getattr(result, "returncode", 0) else "completed"
            return result
        except (KeyboardInterrupt, CancelledError):
            reason = "cancelled"
            raise
        except LLMBudgetExceededError:
            reason = "budget_stop"
            raise
        except (TimeoutError, subprocess.TimeoutExpired):
            reason = "timeout"
            raise
        except SandboxSetupError:
            reason = "setup_error"
            raise
        except AgentVMExecutionError:
            reason = "cancelled" if trace.cancelled else "execution_error"
            raise
        finally:
            _active.reset(token)
            record = trace.finish(reason)
            ledger = kwargs.get("ledger")
            if ledger is not None:
                ledger.vm_record = record
            info = getattr(result, "sandbox_info", None)
            if isinstance(info, dict):
                info["vm_record"] = export(record)

    return run
