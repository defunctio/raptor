"""Host activity is opt-in, read-only and insensitive to guest contents."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import threading
import time
from concurrent.futures import CancelledError, ThreadPoolExecutor
from unittest.mock import patch

import pytest

from core.config import RaptorConfig
from core.config.vm_state import private_directory
from core.llm import cc_agent
from core.llm.dispatcher import client, vm_settlement
from core.sandbox.agent_vm import activity, records, transfer
from core.sandbox.agent_vm.protocol import ProtocolError
from core.sandbox.tests.test_agent_vm_native import guest as guest
from core.sandbox.tests.test_agent_vm_policy import _operator


@pytest.fixture
def feed(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(activity.OPTION, "1")
    return tmp_path / ".config" / "raptor" / "vm-activity"


def _one():
    frame = activity.snapshot(b"test")
    assert frame["state"] == "ok" and not frame["skipped"]
    job, = frame["jobs"]
    return job


@pytest.mark.parametrize("setting", [None, "", "0", "true", "private-fixture"])
def test_writer_disabled_and_readers_never_create_state(feed, monkeypatch, setting):
    if setting is None:
        monkeypatch.delenv(activity.OPTION)
    else:
        monkeypatch.setenv(activity.OPTION, setting)
    trace = records.Trace()
    assert trace.feed is None
    trace.move("queued")
    trace.finish("cancelled")
    assert activity.snapshot(b"test")["state"] == "missing"
    assert not feed.parent.parent.exists()


def test_lifecycle_only_exports_safe_metrics(feed, tmp_path):
    assert RaptorConfig.vm_policy_env()[activity.OPTION] == "1"
    trace = records.Trace()
    trace.policy = "dispatcher-only"
    trace.revision = "d" * 40
    trace.manifest = "e" * 64
    trace.move("queued")
    queued = _one()
    assert queued["phase"] == "queued" and not queued["stale"]
    trace.slots = 3
    trace.accelerator = "tcg"
    trace.move("booting")
    assert _one()["slot_limit"] == 3
    trace.move("transfer")
    trace.sent(b"J", b"private-prompt-and-grant")
    trace.sent(b"F", str(tmp_path).encode())
    trace.sent(b"B", b"private-fixture")
    trace.transferred = True
    trace.move("running")
    running = _one()
    assert running["id"] == queued["id"] and running["input_bytes"] == len(b"private-fixture")
    assert running["phase"] == "running" and running["usd"] is running["requests"] is None
    trace.received(512)
    trace.move("cleanup")
    trace.cleanup = "reaped"
    trace.move("settling")
    assert _one()["phase"] == "settling"
    trace.feed.account(4, 0.004)
    trace.settlement = "pending"
    private = trace.finish("completed")
    job = _one()
    assert job["phase"] == "stopped" and job["exit_reason"] == "completed" and not job["stale"]
    assert job["output_bytes"] == 512 and job["cleanup"] == "reaped"
    assert job["requests"] == 4 and job["usd"] == 0.004 and job["settlement"] == "pending"
    assert job["durations_ms"].keys() == private["durations_ns"].keys()
    sample, = feed.iterdir()
    assert stat.S_IMODE(sample.stat().st_mode) == 0o600 and stat.S_IMODE(feed.stat().st_mode) == 0o700
    assert all(value not in sample.read_text() + json.dumps(job) for value in (
        str(tmp_path), "private-", sample.stem, private["input_sha256"], trace.revision, trace.manifest,
    ))
    assert activity.snapshot(b"a different view")["jobs"][0]["id"] != job["id"]
    assert _one() == job
    with pytest.raises(ProtocolError):
        transfer.open_root(sample, allow_file=True)


def test_lost_writer_is_stale_and_elapsed_stops_advancing(feed):
    trace = records.Trace()
    trace.move("running")
    first = _one()
    time.sleep(0.02)
    assert _one()["elapsed_ms"] > first["elapsed_ms"]
    trace.feed.close()
    stale = _one()
    assert stale["stale"] and stale["phase"] == "running" and stale["exit_reason"] is None
    time.sleep(0.02)
    assert stale == _one()


def test_simultaneous_guests_then_independent_cancellation(feed):
    group = threading.Barrier(5, timeout=8)
    release = threading.Event()

    @records.capture
    def work(i):
        trace = records.current()
        trace.move("queued")
        trace.move("running" if i < 2 else "queued")
        group.wait()
        assert release.wait(8)
        if i == 1:
            raise CancelledError("private-fixture")

    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [pool.submit(work, i) for i in range(4)]
        try:
            group.wait()
            active = activity.snapshot(b"test")["jobs"]
            assert len({job["id"] for job in active}) == 4
            assert sorted(job["phase"] for job in active) == ["queued"] * 2 + ["running"] * 2
            assert all(not j["stale"] for j in active)
        finally:
            release.set()
        for i, task in enumerate(jobs):
            if i == 1:
                with pytest.raises(CancelledError):
                    task.result()
            else:
                task.result()
    stopped = activity.snapshot(b"test")["jobs"]
    assert {j["id"] for j in stopped} == {j["id"] for j in active}
    assert sorted(j["exit_reason"] for j in stopped) == ["cancelled"] + ["completed"] * 3


def test_dashboard_waits_for_a_durable_reviewer_report(tmp_path):
    ledger = cc_agent.AgentSpend()

    def spend(identity, **kwargs):
        return dict(token_id=identity, status="revoked", spent_usd=0.10, requests_made=1,
                    requests_in_flight=0, unpriced_requests=0, unscanned_requests=0)

    with _operator(tmp_path), patch("core.sandbox.run_agent_vm"), patch.object(client, "child_token_spend", spend):
        os.environ[activity.OPTION] = "1"
        cc_agent.run_cc_agent(
            cc_agent.CCDispatchConfig(claude_bin=cc_agent.GUEST_AGENT), target=tmp_path / "fixture",
            caller_label="fixture", prompt="private-prompt", recheck=lambda: False, ledger=ledger,
        )
        before = _one()
        assert before["settlement"] == "unavailable" and before["usd"] == 0.10
        with patch.object(vm_settlement, "_write", side_effect=OSError):
            assert ledger.reconcile(0.40) == 0.40
        assert vm_settlement.recover(ledger.job)["cost_is_lower_bound"]
        assert _one() == before
        assert ledger.reconcile() == 0.40
        final = _one()
        assert final["id"] == before["id"] and final["settlement"] == "settled"
        assert final["usd"] == 0.40 and not final["booking_missing"]


def test_local_dispatcher_recovery_updates_one_row_without_viewer_action(tmp_path):
    ledger = cc_agent.AgentSpend()

    def fake(cmd, **kwargs):
        trace = records.current()
        assert activity.OPTION not in kwargs["env"]
        trace.move("running")
        assert _one()["usd"] is None

    with _operator(tmp_path), patch("core.sandbox.run_agent_vm", fake):
        os.environ[activity.OPTION] = "1"
        with patch.object(client, "child_token_spend", side_effect=OSError("private-fixture")):
            cc_agent.run_cc_agent(
                cc_agent.CCDispatchConfig(claude_bin=cc_agent.GUEST_AGENT), target=tmp_path / "fixture",
                caller_label="fixture", prompt="private-prompt", recheck=lambda: False, ledger=ledger,
            )
        before = _one()
        assert before["settlement"] == "unavailable"
        ledger.reconcile(0.15)
        assert _one()["usd"] == 0.15
        vm_settlement.recover(ledger.job)
        with patch.object(client, "child_token_spend", side_effect=AssertionError("read-only")):
            after = _one()
            assert after["id"] == before["id"] and after["settlement"] == "settled"
            assert after["usd"] == 0.15 and not after["booking_missing"]
            assert ledger.job not in json.dumps(after) and _one() == after
            journal = private_directory("vm-settlements", create=False)
            journal.rename(journal.with_name("offline"))
            assert _one()["booking_missing"] and _one()["settlement"] == "unavailable"
            assert not journal.exists()


@pytest.mark.parametrize("change", [
    "link", "hardlink", "fifo", "shared", "oversize", "truncated", "label", "future", "phase", "nan",
])
def test_invalid_samples_are_never_served_or_repaired(feed, tmp_path, change):
    records.Trace().finish("completed")
    sample, = feed.iterdir()
    data = json.loads(sample.read_text())
    if change == "link":
        sample.symlink_to(sample.rename(tmp_path / "other"))
    elif change == "hardlink":
        (tmp_path / "copy").hardlink_to(sample)
    elif change == "fifo":
        sample.unlink()
        os.mkfifo(sample)
    elif change == "shared":
        sample.chmod(0o640)
    elif change == "oversize":
        sample.write_text(" " * (activity.MAX_BYTES + 1))
    elif change == "truncated":
        sample.write_text("{")
    else:
        if change == "label":
            data["record"]["cleanup"] = "private-fixture"
        elif change == "future":
            data["schema"] = 2
        elif change == "phase":
            data["phase"] = "running"
        elif change == "nan":
            data["usd"] = float("nan")
        sample.write_text(json.dumps(data))
        if change == "phase":
            # A read may advance atime even when the reader changes no bytes.
            os.utime(sample, ns=(0, sample.stat().st_mtime_ns))

    def unchanged_fields():
        info = sample.lstat()
        return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_uid,
                info.st_gid, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    state = unchanged_fields()
    frame = activity.snapshot(b"test")
    assert frame["jobs"] == [] and frame["skipped"] == 1
    assert "private-fixture" not in json.dumps(frame) and unchanged_fields() == state


def test_expiration_and_count_limits_do_not_evict_live_writers(feed, monkeypatch):
    monkeypatch.setattr(activity, "MAX_JOBS", 3)
    live = records.Trace()
    live.move("queued")
    live_id = _one()["id"]
    old, = feed.iterdir()
    os.utime(old, (0, 0))
    records.Trace().finish("completed")
    ended, = (path for path in feed.iterdir() if path != old)
    os.utime(ended, (0, 0))
    assert _one()["id"] == live_id
    for _ in range(5):
        records.Trace().finish("cancelled")
    assert not ended.exists() and old.exists()
    frame = activity.snapshot(b"test")
    assert len(frame["jobs"]) == 3 and frame["state"] == "limited"
    assert frame["jobs"][0]["id"] == live_id
    live.finish("cancelled")


def test_busy_cleaner_does_not_block_publication_and_live_rows_come_first(feed, monkeypatch):
    monkeypatch.setattr(activity, "MAX_JOBS", 3)
    for _ in range(3):
        records.Trace().finish("completed")
    lock = os.open(feed, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        trace = records.Trace()
        trace.move("running")
        frame = activity.snapshot(b"test")
        assert frame["state"] == "limited" and len(frame["jobs"]) == 3
        active = frame["jobs"][0]
        assert active["phase"] == "running" and not active["stale"]
    finally:
        os.close(lock)
    records.Trace().finish("cancelled")
    assert len(list(feed.iterdir())) == 3
    assert activity.snapshot(b"test")["jobs"][0]["id"] == active["id"]
    trace.finish("completed")


def test_invalid_sample_does_not_break_other_jobs(feed):
    records.Trace().finish("completed")
    path, = feed.iterdir()
    malformed = json.loads(path.read_bytes())
    malformed["record"]["input_bytes"] = 2**58
    path.write_text(json.dumps(malformed))
    records.Trace().finish("timeout")
    frame = activity.snapshot(b"test")
    job, = frame["jobs"]
    assert frame["skipped"] == 1 and job["exit_reason"] == "timeout"


@pytest.mark.parametrize("unsafe", ["outside", "symlink", "shared"])
def test_unavailable_feed_does_not_mask_stop_or_create_outside_state(feed, tmp_path, unsafe, caplog):
    outside = tmp_path / "private-fixture"
    outside.mkdir(mode=0o700)
    if unsafe == "outside":
        (tmp_path / ".config").symlink_to(outside)
    elif unsafe == "symlink":
        feed.parent.mkdir(parents=True)
        feed.symlink_to(outside)
    else:
        feed.mkdir(parents=True)
        feed.chmod(0o750)

    @records.capture
    def stop(*, ledger):
        records.current().move("queued")
        raise CancelledError("private-fixture")

    ledger = cc_agent.AgentSpend()
    with pytest.raises(CancelledError):
        stop(ledger=ledger)
    assert ledger.vm_record["exit_reason"] == "cancelled"
    assert not list(outside.iterdir()) and activity.snapshot(b"test")["state"] == "unavailable"
    assert "private-fixture" not in caplog.text and str(tmp_path) not in caplog.text


def test_unknown_fields_stripped_and_bad_counters_never_look_measured(feed):
    trace = records.Trace()
    trace.feed.account(True, float("inf"))
    trace.finish("completed")
    sample, = feed.iterdir()
    prior = json.loads(sample.read_text())
    prior["record"]["untrusted"] = "private-fixture"
    prior["record"]["durations_ns"]["extra"] = "private-fixture"
    sample.write_text(json.dumps(prior))
    job = _one()
    assert job["requests"] is job["usd"] is None
    assert "private-fixture" not in json.dumps(job)


@pytest.mark.integration
@pytest.mark.fresh_process
@pytest.mark.usefixtures("guest")
def test_probe_activity_with_local_dispatcher(tmp_path, monkeypatch):
    """Observe the real handshakes and host cleanup with a probe-only guest."""
    from core.sandbox.agent_vm import runner

    target = tmp_path / "target"
    config = cc_agent.CCDispatchConfig(
        claude_bin=cc_agent.GUEST_AGENT, add_dirs=(str(target),), timeout_s=210, system_prompt="probe role",
    )
    phases = []
    original = activity.Publisher.update

    def observe(self, *args, **kwargs):
        original(self, *args, **kwargs)
        phases.append(_one()["phase"])

    monkeypatch.setattr(activity.Publisher, "update", observe)
    ledger = cc_agent.AgentSpend()
    with _operator(tmp_path):
        os.environ[activity.OPTION] = "1"
        result = cc_agent.run_cc_agent(
            config, prompt="offline review", target=target, recheck=lambda: False,
            caller_label="fixture", ledger=ledger,
        )
        ledger.reconcile()
        job = _one()
        assert job["accelerator"] == runner._runtime().accelerator
        assert list(dict.fromkeys(phases)) == ["queued", "booting", "transfer", "running", "settling", "stopped"]
        assert result.returncode == 0 and job["cleanup"] == "reaped" and job["exit_reason"] == "completed"
        assert job["input_bytes"] == (target / "source.txt").stat().st_size
        assert job["output_bytes"] >= len(result.stdout.encode()) > 0
        assert job["settlement"] == "settled" and job["usd"] == 0 and job["requests"] == 0
        assert ledger.job and all(fragment not in json.dumps(job) for fragment in (
            ledger.job, str(tmp_path), "offline review", "probe role", "review probe", "private-fixture",
        ))
