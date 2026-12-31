"""Private, crash-recoverable charge records for disposable VM jobs."""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import stat
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from core.llm.budget_errors import LLMBudgetExceededError
from core.llm.cost import INCOMPLETE_SETTLEMENTS, sanitize_cost

STATES = (*INCOMPLETE_SETTLEMENTS, "settled")
logger = logging.getLogger(__name__)


def _check(ok: bool) -> None:
    if not ok:
        raise ValueError("invalid VM settlement record")


def _directory() -> Path:
    # VM input traversal and explicit grants both exclude .config.
    home = Path.home()
    _check(home.is_absolute() and home != Path("/"))
    info = home.lstat()
    _check(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o022)
    directory = home
    for part in (".config", "raptor", "vm-settlements"):
        directory = directory / part
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        _check(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
               and not info.st_mode & (0o077 if part == "vm-settlements" else 0o022))
    return directory


def _endpoint(child: Path) -> str:
    from core.sandbox.agent_vm.runner import check_child_socket

    check_child_socket(child)
    info = child.lstat()
    value = f"{info.st_dev}:{info.st_ino}:{info.st_ctime_ns}"
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def _amount(value: object) -> bool:
    return type(value) in (int, float) and value == sanitize_cost(value)


def classify(spend: dict, revoked: bool) -> tuple[float, str]:
    """A drained request can still lack a usable price or usage record."""
    pending = spend.get("requests_in_flight")
    unpriced = spend.get("unpriced_requests")
    unscanned = spend.get("unscanned_requests")
    raw = spend.get("spent_usd")
    booked = sanitize_cost(raw)
    if (not revoked or spend.get("status") != "revoked"
            or any(type(n) is not int or n < 0 for n in (pending, unpriced, unscanned))
            or not _amount(raw) or unscanned):
        return booked, "unavailable"
    if pending:
        return booked, "pending"
    return booked, "unpriced" if unpriced else "settled"


def _handle(token_id: str, endpoint: str) -> str:
    _check(isinstance(token_id, str) and re.fullmatch("[0-9a-f]{16}", token_id) is not None)
    _check(isinstance(endpoint, str) and re.fullmatch("[0-9a-f]{64}", endpoint) is not None)
    return hashlib.sha256((endpoint + token_id).encode("ascii")).hexdigest()[:32]


@contextmanager
def _locked(handle: str, *, wait: bool = True, create: bool = False,
            retries: tuple[float, ...] = ()) -> Iterator[Path]:
    _check(re.fullmatch("[0-9a-f]{32}", handle) is not None)
    directory = _directory()
    # A separate inode stays locked across atomic replacements. A fork can
    # retain the lock until the last copy of the descriptor closes.
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(directory / (handle + ".lock"), flags | os.O_CREAT if create else flags, 0o600)
    try:
        info = os.fstat(fd)
        _check(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
               and info.st_nlink == 1 and not info.st_mode & 0o077)
        for delay in (0.0, *retries):
            if delay:
                time.sleep(delay)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
                break
            except BlockingIOError:
                continue
        else:
            raise BlockingIOError("VM settlement record busy")
        yield directory / (handle + ".json")
    finally:
        os.close(fd)


def _write(path: Path, data: dict) -> None:
    payload = (json.dumps(data, sort_keys=True, allow_nan=False) + "\n").encode("ascii")
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".settlement-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _read(path: Path) -> dict:
    info = path.lstat()
    _check(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1
           and not info.st_mode & 0o077 and 0 < info.st_size <= 4096)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        _check(os.path.samestat(info, os.fstat(fd)))
        doc = json.loads(stream.read(4097))
    _check(isinstance(doc, dict) and type(doc.get("schema")) is int)
    if doc["schema"] == 1:
        # Older records had no separate report step. Preserve their recorded
        # result, upgrading the format only on the next actual write.
        _check("status" in doc and "dispatcher_status" not in doc and "report_pending" not in doc)
        doc.update(schema=2, dispatcher_status=doc.pop("status"), report_pending=False)
    _check(doc.keys() == {
        "schema", "token_id", "endpoint", "initial_usd", "initial_status",
        "dispatcher_usd", "reported_usd", "dispatcher_status", "report_pending",
    })
    _check(path.stem == _handle(doc["token_id"], doc["endpoint"])
           and doc["schema"] == 2 and type(doc["report_pending"]) is bool
           and doc["dispatcher_status"] in STATES and doc["initial_status"] in STATES
           and all(_amount(doc[key]) for key in ("initial_usd", "dispatcher_usd", "reported_usd"))
           and doc["dispatcher_usd"] >= doc["initial_usd"])
    return doc


def _status(data: dict) -> str:
    # Only the caller parsing the CLI output can complete this step. Even
    # a definitive dispatcher retry cannot vouch for a lost report.
    if data["report_pending"] and data["dispatcher_status"] == "settled":
        return "unavailable"
    return data["dispatcher_status"]


def _summary(handle: str, data: dict) -> dict:
    # One cumulative amount per job, never a second debit. A guest's own
    # observation and the dispatcher describe the same provider requests.
    original = max(data["initial_usd"], data["reported_usd"])
    current = max(data["dispatcher_usd"], data["reported_usd"])
    status = _status(data)
    return {
        "job": handle, "initial_status": data["initial_status"], "initial_usd": original,
        "initial_dispatcher_usd": data["initial_usd"], "dispatcher_usd": data["dispatcher_usd"],
        "reported_usd": data["reported_usd"],
        "status": status, "reconciled_usd": current, "report_pending": data["report_pending"],
        "cost_is_lower_bound": status != "settled",
    }


@dataclass
class Booking:
    path: Path

    @property
    def handle(self) -> str:
        return self.path.stem

    def finish(self, amount: float, status: str, *, setup_refused: bool = False) -> str:
        _check(status in STATES and _amount(amount))
        data = _read(self.path)
        data.update(initial_usd=amount, dispatcher_usd=amount, initial_status=status, dispatcher_status=status)
        if setup_refused:
            data["report_pending"] = False
        _write(self.path, data)
        return _status(data)


@contextmanager
def begin(token_id: str, child: Path, *, expect_report: bool = False) -> Iterator[Booking]:
    """Commit the recovery reference before the VM can receive its child grant."""
    endpoint = _endpoint(child)
    handle = _handle(token_id, endpoint)
    with _locked(handle, wait=False, create=True) as path:
        _check(not os.path.lexists(path))
        _write(path, {
            "schema": 2, "token_id": token_id, "endpoint": endpoint, "report_pending": expect_report,
            "initial_usd": 0.0, "dispatcher_usd": 0.0, "reported_usd": 0.0,
            "initial_status": "unavailable", "dispatcher_status": "unavailable",
        })
        yield Booking(path)


def reported(handle: str, amount: float, *, dispatcher_floor: float = 0.0) -> tuple[float, str]:
    """Return the best observed total even if the report needs a retry."""
    _check(_amount(amount) and _amount(dispatcher_floor))
    try:
        # The reviewer may release its ledger after a single call. Give
        # brief recovery writes time to finish, never wait on a stuck owner.
        with _locked(handle, wait=False, retries=(0.01, 0.02, 0.04, 0.08, 0.16)) as path:
            data = _read(path)
            restore_dispatcher = dispatcher_floor > data["dispatcher_usd"]
            if restore_dispatcher:
                # A failed finish may have lost the original receipt. Keep
                # its amount separate from CLI usage until recovery confirms it.
                data.update(dispatcher_usd=dispatcher_floor, dispatcher_status="unavailable")
            total = max(amount, data["reported_usd"], data["dispatcher_usd"])
            save_report = data["report_pending"] or amount > data["reported_usd"]
            if save_report or restore_dispatcher:
                # A rename may be visible even after directory fsync fails.
                # Only a CLI report needs a separate acknowledgement.
                data.update(reported_usd=max(amount, data["reported_usd"]), report_pending=save_report)
                try:
                    _write(path, data)
                    if save_report:
                        data["report_pending"] = False
                        _write(path, data)
                except LLMBudgetExceededError:
                    raise
                except (OSError, ValueError, RuntimeError):
                    logger.warning("Could not retain the VM report floor for recovery")
                    return total, "unavailable"
            return total, _status(data)
    except BlockingIOError:
        # A recovery or an inherited lock can outlive the caller. Read the
        # last atomic snapshot without trying to acknowledge or update it.
        data = _read(_directory() / (handle + ".json"))
        logger.warning("VM settlement record busy, report needs a retry")
        return max(amount, dispatcher_floor, data["reported_usd"], data["dispatcher_usd"]), "unavailable"


def history() -> Iterator[dict]:
    # glob suppresses some directory access errors, making a failed audit
    # look like a successful listing with zero charges.
    for path in sorted(path for path in _directory().iterdir() if path.name.endswith(".json")):
        yield _summary(path.stem, _read(path))


def recover(handle: str) -> dict:
    """Retry an inactive booking through this worker's authenticated dispatcher."""
    from core.llm.dispatcher import client
    from core.sandbox.errors import SandboxSetupError

    with _locked(handle, wait=False) as path:
        data = _read(path)
        before = _summary(handle, data)
        if data["dispatcher_status"] != "settled":
            token_id = data["token_id"]
            try:
                worker = Path(os.environ.get("RAPTOR_LLM_SOCKET", ""))
                _check(worker.is_absolute() and worker.name == "llm.sock"
                       and _endpoint(worker.with_name("llm-child.sock")) == data["endpoint"])
                revoked = client.revoke_child_token(token_id, socket_path=str(worker))
                _check(revoked.get("revoked") is True and revoked.get("token_id") == token_id)
                spend = client.child_token_spend(token_id, socket_path=str(worker), wait_for_settlement=True)
                _check(spend.get("token_id") == token_id)
                booked, state = classify(spend, True)
                _check(booked >= data["dispatcher_usd"])
            except LLMBudgetExceededError:
                raise
            except (OSError, ValueError, RuntimeError, AttributeError, SandboxSetupError):
                booked, state = data["dispatcher_usd"], "unavailable"
            if (booked, state) != (data["dispatcher_usd"], data["dispatcher_status"]):
                data.update(dispatcher_usd=booked, dispatcher_status=state)
                _write(path, data)
        after = _summary(handle, data)
        return {**after, "increase_usd": after["reconciled_usd"] - before["reconciled_usd"]}
