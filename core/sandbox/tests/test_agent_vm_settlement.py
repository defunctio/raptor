"""Exercise durable VM booking recovery without a provider or a guest."""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import threading
from concurrent.futures import CancelledError, ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from core.llm.budget_errors import LLMBudgetExceededError
from core.llm.dispatcher import client, vm_settlement as journal
from core.sandbox.tests.test_agent_vm_policy import _operator
from core.testing.module_bindings import patch_module_attribute
from vm.agent import reconcile

PUBLIC_ID = "7" * 16


@pytest.fixture
def route(tmp_path, short_sock_dir, monkeypatch):
    child = short_sock_dir / "llm-child.sock"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("RAPTOR_LLM_SOCKET", str(child.with_name("llm.sock")))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "private-fixture")
    revoked = Mock(return_value={"revoked": True, "token_id": PUBLIC_ID})
    spend = Mock(return_value={
        "token_id": PUBLIC_ID, "spent_usd": 0.75, "status": "revoked", "requests_in_flight": 0,
        "unpriced_requests": 0, "unscanned_requests": 0,
    })
    monkeypatch.setattr(client, "revoke_child_token", revoked)
    monkeypatch.setattr(client, "child_token_spend", spend)
    monkeypatch.setattr(client, "mint_child_token", lambda *a, **kw: pytest.fail("unexpected mint"))
    monkeypatch.setattr("core.sandbox.run_agent_vm", lambda *a, **kw: pytest.fail("unexpected launch"))
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(child))
        yield SimpleNamespace(child=child, revoked=revoked, spend=spend)


def _pending(route):
    with journal.begin(PUBLIC_ID, route.child) as booking:
        booking.finish(0.25, "pending")
    return booking.handle


def test_delayed_usage_replaces_floor_once_and_retains_higher_cli_cost(route):
    handle = _pending(route)
    journal.reported(handle, 0.40)
    route.spend.return_value.update(requests_in_flight=1, spent_usd=0.35)
    waiting = journal.recover(handle)
    assert waiting["cost_is_lower_bound"] and waiting["increase_usd"] == 0.0
    route.spend.return_value.update(requests_in_flight=0, spent_usd=0.75)
    settled = journal.recover(handle)
    assert settled["initial_usd"] == 0.4 and settled["reconciled_usd"] == 0.75
    assert settled["initial_status"] == "pending" and settled["increase_usd"] == pytest.approx(0.35)
    assert not settled["cost_is_lower_bound"]
    assert journal.recover(handle)["increase_usd"] == 0.0
    assert route.spend.call_count == 2
    journal.reported(handle, 0.80)
    journal.reported(handle, 0.20)
    assert journal.recover(handle)["reconciled_usd"] == 0.8


def test_report_write_failure_never_certifies_a_lower_dispatcher_total(route, caplog):
    from core.llm.cc_agent import AgentSpend

    with journal.begin(PUBLIC_ID, route.child, expect_report=True) as booking:
        booking.finish(0.10, "settled")
    ledger = AgentSpend(0.10, "settled", booking.handle)
    with patch.object(journal, "_write", side_effect=OSError("private-fixture")):
        assert ledger.reconcile(0.40) == 0.40
    assert ledger.settlement == "unavailable" and "private-fixture" not in caplog.text
    prior, = journal.history()
    assert prior["report_pending"] and prior["cost_is_lower_bound"]
    retry = journal.recover(booking.handle)
    assert retry["reconciled_usd"] == 0.10 and retry["status"] == "unavailable"
    assert retry["increase_usd"] == 0 and retry["cost_is_lower_bound"]

    # A retry without the original CLI envelope still has the in-memory floor.
    assert ledger.reconcile() == 0.40 and ledger.settlement == "settled"
    final = journal.recover(booking.handle)
    assert not final["report_pending"] and not final["cost_is_lower_bound"]
    assert final["increase_usd"] == 0 and final["reconciled_usd"] == 0.40
    route.spend.assert_not_called()


@pytest.mark.parametrize("recover_first", [False, True])
def test_retry_retains_dispatcher_minimum_after_failed_finish(route, recover_first):
    from core.llm.cc_agent import AgentSpend

    with journal.begin(PUBLIC_ID, route.child, expect_report=True) as booking:
        with patch.object(journal, "_write", side_effect=OSError), pytest.raises(OSError):
            booking.finish(0.75, "settled")
    ledger = AgentSpend(0.75, "unavailable", booking.handle)
    route.spend.return_value.update(spent_usd=0.10)
    if recover_first:
        # Another worker could only see the initial zero before the retry.
        assert journal.recover(booking.handle)["cost_is_lower_bound"]
    assert ledger.reconcile(0.20) == 0.75 and ledger.settlement == "unavailable"
    retry = journal.recover(booking.handle)
    assert retry["dispatcher_usd"] == 0.75 and retry["reported_usd"] == 0.20
    assert retry["cost_is_lower_bound"] and retry["reconciled_usd"] == 0.75
    route.spend.return_value.update(spent_usd=0.75)
    assert journal.recover(booking.handle)["status"] == "settled"
    assert ledger.reconcile() == 0.75 and ledger.settlement == "settled"


def test_dispatcher_only_retry_never_creates_a_report_obligation(route):
    from core.llm.cc_agent import AgentSpend

    with journal.begin(PUBLIC_ID, route.child, expect_report=False) as booking:
        with patch.object(journal, "_write", side_effect=OSError), pytest.raises(OSError):
            booking.finish(0.75, "settled")
    ledger = AgentSpend(0.75, "unavailable", booking.handle)
    written = []
    write = journal._write

    def save(path, data):
        written.append(data["report_pending"])
        write(path, data)

    with patch.object(journal, "_write", side_effect=save):
        assert ledger.reconcile() == 0.75 and ledger.settlement == "unavailable"
    assert written == [False]
    final = journal.recover(booking.handle)
    assert final["status"] == "settled" and final["reconciled_usd"] == 0.75


def test_recovered_total_survives_failed_save_and_later_failed_read(route):
    from core.llm.cc_agent import AgentSpend

    with journal.begin(PUBLIC_ID, route.child, expect_report=True) as booking:
        booking.finish(0.10, "pending")
    ledger = AgentSpend(0.10, "pending", booking.handle)
    assert journal.recover(booking.handle)["dispatcher_usd"] == 0.75
    with patch.object(journal, "_write", side_effect=OSError):
        assert ledger.reconcile(0.25) == 0.75
    prior, = journal.history()
    assert prior["report_pending"] and ledger.settlement == "unavailable"
    assert ledger.reconcile() == 0.75 and ledger.settlement == "settled"
    with patch.object(journal, "_read", side_effect=OSError):
        assert ledger.reconcile() == 0.75 and ledger.settlement == "unavailable"
    assert ledger.reconcile() == 0.75 and ledger.settlement == "settled"
    final, = journal.history()
    assert final["reported_usd"] == 0.25 and final["dispatcher_usd"] == 0.75


def test_visible_but_unsynced_report_stays_pending_on_retry(route):
    from core.llm.cc_agent import AgentSpend

    with journal.begin(PUBLIC_ID, route.child, expect_report=True) as booking:
        assert booking.finish(0.10, "settled") == "unavailable"
    ledger = AgentSpend(0.10, "unavailable", booking.handle)
    fsync = os.fsync

    def fail_directory_sync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("directory sync failed")
        fsync(fd)

    with patch.object(os, "fsync", side_effect=fail_directory_sync):
        for amount in (0.40, 0.0):
            assert ledger.reconcile(amount) == 0.40 and ledger.settlement == "unavailable"
            prior = journal.recover(booking.handle)
            assert prior["reported_usd"] == 0.40 and prior["report_pending"]
            assert prior["cost_is_lower_bound"] and prior["status"] == "unavailable"
    assert ledger.reconcile() == 0.40 and ledger.settlement == "settled"
    final, = journal.history()
    assert not final["report_pending"] and final["reconciled_usd"] == 0.40
    route.spend.assert_not_called()


def test_single_report_call_survives_brief_recovery_contention(route, monkeypatch):
    from core.llm.cc_agent import AgentSpend

    with journal.begin(PUBLIC_ID, route.child, expect_report=True) as booking:
        booking.finish(0.10, "settled")
    ledger = AgentSpend(0.10, "unavailable", booking.handle)
    attempts = []
    lock = journal.fcntl.flock

    def contended(fd, flags):
        assert flags & journal.fcntl.LOCK_NB
        attempts.append(flags)
        if len(attempts) <= 2:
            raise BlockingIOError
        return lock(fd, flags)

    with monkeypatch.context() as local:
        patch_module_attribute(local, journal, "fcntl", "flock", contended)
        assert ledger.reconcile(0.40) == 0.40
    assert len(attempts) == 3 and ledger.settlement == "settled"
    final = journal.recover(booking.handle)
    assert final["reported_usd"] == 0.40 and not final["cost_is_lower_bound"]


def test_busy_report_uses_committed_total_after_bounded_wait_and_can_retry(route):
    from core.llm.cc_agent import AgentSpend

    with journal.begin(PUBLIC_ID, route.child, expect_report=True) as booking:
        booking.finish(0.10, "pending")
    ledger = AgentSpend(0.10, "pending", booking.handle)
    assert journal.recover(booking.handle)["dispatcher_usd"] == 0.75
    with ThreadPoolExecutor(max_workers=1) as pool:
        # Hold the lock past dispatch, as a fork with an inherited descriptor can.
        with journal._locked(booking.handle, wait=False):
            assert pool.submit(ledger.reconcile, 0.25).result(timeout=5) == 0.75
            prior, = journal.history()
            assert prior["report_pending"] and prior["reported_usd"] == 0.0
            assert ledger.settlement == "unavailable"
    assert ledger.reconcile() == 0.75 and ledger.settlement == "settled"
    final, = journal.history()
    assert final["reported_usd"] == 0.25 and not final["report_pending"]


@pytest.mark.parametrize("reported", [0.0, 0.25, 0.75, 0.90])
def test_dispatcher_recovery_cannot_complete_an_interrupted_report(route, reported):
    with journal.begin(PUBLIC_ID, route.child, expect_report=True) as booking:
        booking.finish(0.10, "pending")
    recovered = journal.recover(booking.handle)
    assert recovered["dispatcher_usd"] == 0.75 and recovered["cost_is_lower_bound"]
    assert recovered["report_pending"] and recovered["status"] == "unavailable"
    assert journal.recover(booking.handle)["increase_usd"] == 0
    journal.reported(booking.handle, reported)
    done = journal.recover(booking.handle)
    assert not done["report_pending"] and not done["cost_is_lower_bound"]
    assert done["reconciled_usd"] == max(0.75, reported)
    route.spend.assert_called_once()


def test_legacy_booking_is_read_without_rewriting_then_upgraded_on_retry(route):
    handle = _pending(route)
    path = journal._directory() / (handle + ".json")
    legacy = json.loads(path.read_bytes())
    legacy.update(schema=1, status=legacy.pop("dispatcher_status"))
    del legacy["report_pending"]
    path.write_text(json.dumps(legacy))
    prior, = journal.history()
    assert prior["status"] == "pending" and json.loads(path.read_bytes()) == legacy
    assert journal.recover(handle)["status"] == "settled"
    assert json.loads(path.read_bytes())["schema"] == 2


def test_listing_distinguishes_an_empty_history_from_an_unreadable_one(route, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["reconcile"])
    assert reconcile.main() == 0
    assert json.loads(capsys.readouterr().out) == {"jobs": []}
    _pending(route)
    with patch.object(Path, "iterdir", side_effect=PermissionError("private-fixture")):
        assert reconcile.main() == 2
    assert json.loads(capsys.readouterr().out) == {"status": "unavailable"}
    route.spend.assert_not_called()


def test_dead_worker_leaves_only_a_public_reference_and_releases_lock(route, tmp_path):
    # Exit without running any Python finalizers, as in a killed worker.
    program = """
import os, sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
from core.llm.dispatcher.vm_settlement import begin
with begin(sys.argv[1], Path(sys.argv[2])):
    os._exit(17)
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", program, PUBLIC_ID, str(route.child)],
        cwd=Path(__file__).resolve().parents[3], timeout=30, stdin=subprocess.DEVNULL,
        env={"PATH": os.defpath, "HOME": str(tmp_path)}, capture_output=True,
    )
    assert result.returncode == 17 and not result.stdout
    prior, = journal.history()
    assert prior["cost_is_lower_bound"] and prior["initial_usd"] == 0.0
    assert journal.recover(prior["job"])["reconciled_usd"] == 0.75
    committed, = journal.history()
    assert committed["status"] == "settled" and committed["initial_status"] == "unavailable"
    for file in journal._directory().iterdir():
        assert file.stat().st_mode & 0o077 == 0
        raw = file.read_text()
        assert "private-fixture" not in raw and str(route.child) not in raw


def test_live_job_and_concurrent_recovery_are_exclusive(route):
    with journal.begin(PUBLIC_ID, route.child) as booking:
        with pytest.raises(BlockingIOError):
            journal.recover(booking.handle)
        route.revoked.assert_not_called()
        booking.finish(0.25, "pending")
    entered, release = threading.Event(), threading.Event()

    def delay(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=10)
        return route.spend.return_value

    route.spend.side_effect = delay
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(journal.recover, booking.handle)
        try:
            assert entered.wait(timeout=10)
            with pytest.raises(BlockingIOError):
                journal.recover(booking.handle)
        finally:
            release.set()
        assert first.result()["increase_usd"] == 0.50
    assert journal.recover(booking.handle)["increase_usd"] == 0.0
    route.revoked.assert_called_once()
    route.spend.assert_called_once()


@pytest.mark.parametrize("change", [
    {"unpriced_requests": 1}, {"unscanned_requests": 1}, {"requests_in_flight": 1},
    {"spent_usd": float("nan")}, {"spent_usd": float("inf")}, {"spent_usd": True},
    {"spent_usd": 0.1}, {"status": "active"}, {"requests_in_flight": -1},
    {"unpriced_requests": None}, {"token_id": "other"},
])
def test_incomplete_data_never_erases_the_lower_bound(route, change):
    handle = _pending(route)
    route.spend.return_value.update(change)
    result = journal.recover(handle)
    assert result["cost_is_lower_bound"] and result["reconciled_usd"] >= 0.25


def test_missing_dispatcher_or_reused_socket_cannot_close_a_record(route, monkeypatch):
    handle = _pending(route)
    monkeypatch.delenv("RAPTOR_LLM_SOCKET")
    assert journal.recover(handle)["status"] == "unavailable"
    monkeypatch.setenv("RAPTOR_LLM_SOCKET", str(route.child.with_name("llm.sock")))
    route.child.unlink()
    with socket.socket(socket.AF_UNIX) as other:
        other.bind(str(route.child))
        assert journal.recover(handle)["cost_is_lower_bound"]
    route.revoked.assert_not_called()


def test_budget_stop_remains_terminal_and_retry_does_not_run_job(route):
    handle = _pending(route)
    route.spend.side_effect = LLMBudgetExceededError("budget exceeded")
    with pytest.raises(LLMBudgetExceededError):
        journal.recover(handle)
    item, = journal.history()
    assert item["status"] == "pending" and item["reconciled_usd"] == 0.25


def test_private_cli_summary_and_permanent_unavailability(route, monkeypatch, capsys):
    handle = _pending(route)
    route.spend.side_effect = OSError("private-fixture")
    monkeypatch.setattr(sys, "argv", ["reconcile", "--retry", handle])
    for _ in range(2):
        assert reconcile.main() == 1
        raw = capsys.readouterr().out
        assert "private-fixture" not in raw and PUBLIC_ID not in raw
        assert json.loads(raw)["reconciled_usd"] == 0.25
    monkeypatch.setattr(sys, "argv", ["reconcile"])
    assert reconcile.main() == 0
    assert json.loads(capsys.readouterr().out)["jobs"][0]["cost_is_lower_bound"]


@pytest.mark.parametrize("bad", ["symlink", "hardlink", "shared", "malformed", "wrong-id"])
def test_reject_untrusted_record_before_contact(route, bad):
    handle = _pending(route)
    path = journal._directory() / (handle + ".json")
    if bad == "symlink":
        path.symlink_to(path.rename(path.with_suffix(".other")))
    elif bad == "hardlink":
        path.with_suffix(".other").hardlink_to(path)
    elif bad == "shared":
        path.chmod(0o640)
    elif bad == "malformed":
        path.write_text("{")
    else:
        path.write_text(path.read_text().replace(PUBLIC_ID, "8" * 16))
    with pytest.raises((ValueError, OSError)):
        journal.recover(handle)
    route.revoked.assert_not_called()


def test_dispatch_registers_before_launch_and_recovers_with_the_real_local_dispatcher(tmp_path):
    from core.llm import cc_agent as agent

    ledger = agent.AgentSpend()
    captured = []

    def inspect(cmd, **kwargs):
        record, = journal.history()
        assert record["job"] == ledger.job and record["cost_is_lower_bound"] and record["report_pending"]
        with pytest.raises(BlockingIOError):
            journal.recover(record["job"])
        captured.append(kwargs["env"]["ANTHROPIC_AUTH_TOKEN"])

    with _operator(tmp_path), patch("core.sandbox.run_agent_vm", inspect):
        with patch.object(client, "child_token_spend", side_effect=OSError("offline")):
            agent.run_cc_agent(
                agent.CCDispatchConfig(claude_bin=agent.GUEST_AGENT),
                target=tmp_path / "target", caller_label="fixture", prompt="sample",
                recheck=lambda: False, ledger=ledger,
            )
        assert ledger.job and ledger.settlement == "unavailable"
        assert ledger.reconcile(0.15) == 0.15
        summary = journal.recover(ledger.job)
        assert summary["status"] == "settled" and summary["reconciled_usd"] == 0.15
        assert summary["increase_usd"] == 0
        assert not summary["cost_is_lower_bound"]
        assert len(captured) == 1
        for path in journal._directory().iterdir():
            assert captured[0] not in path.read_text()


@pytest.mark.parametrize("capture,stream,expected", [
    (False, False, False), (True, False, True), (False, True, True), (True, True, True),
])
def test_only_json_dispatch_with_a_ledger_requires_report_acknowledgment(tmp_path, capture, stream, expected):
    from core.llm import cc_agent as agent

    ledger = agent.AgentSpend()
    with _operator(tmp_path), patch("core.sandbox.run_agent_vm"):
        agent.run_cc_agent(
            agent.CCDispatchConfig(claude_bin=agent.GUEST_AGENT, capture_json_envelope=capture,
                                   stream_json=stream),
            target=tmp_path / "target", caller_label="fixture", prompt="sample",
            recheck=lambda: False, ledger=ledger,
        )
        prior, = journal.history()
        assert prior["initial_status"] == "settled" and prior["report_pending"] is expected
        assert ledger.settlement == prior["status"] == ("unavailable" if expected else "settled")
        if expected:
            with patch.object(journal, "_write", side_effect=OSError):
                assert ledger.reconcile(0.40) == 0.40 and ledger.settlement == "unavailable"
            assert journal.recover(ledger.job)["cost_is_lower_bound"]
            assert ledger.reconcile() == 0.40 and ledger.settlement == "settled"
        final, = journal.history()
        assert not final["report_pending"] and not final["cost_is_lower_bound"]


@pytest.mark.parametrize("before_grant", [True, False])
def test_only_confirmed_batch_refusal_clears_report_on_cancellation(tmp_path, before_grant):
    from core.llm import cc_agent as agent
    from core.sandbox.agent_vm.cancellation import ReviewBatch

    batch = ReviewBatch()
    ledger = agent.AgentSpend()

    def cancel(*args, **kwargs):
        batch.cancel(RuntimeError("fixture"))
        if before_grant:
            batch.check()
        # An unspecified cancellation is not proof the guest never ran.
        raise CancelledError

    with _operator(tmp_path), patch("core.sandbox.run_agent_vm", side_effect=cancel):
        with pytest.raises(CancelledError):
            batch.run(lambda: agent.run_cc_agent(
                agent.CCDispatchConfig(claude_bin=agent.GUEST_AGENT), target=tmp_path / "target",
                caller_label="fixture", prompt="sample", recheck=lambda: False, ledger=ledger,
            ))
        retry = journal.recover(ledger.job)
        assert retry["report_pending"] is not before_grant
        assert ledger.settlement == retry["status"] == ("settled" if before_grant else "unavailable")


def test_refused_setup_needs_dispatcher_recovery_but_has_no_cli_report(tmp_path):
    from core.llm import cc_agent as agent
    from core.sandbox import SandboxSetupError

    ledger = agent.AgentSpend()
    with _operator(tmp_path), patch("core.sandbox.run_agent_vm", side_effect=SandboxSetupError("refused")):
        with patch.object(client, "child_token_spend", side_effect=OSError), pytest.raises(SandboxSetupError):
            agent.run_cc_agent(
                agent.CCDispatchConfig(claude_bin=agent.GUEST_AGENT), target=tmp_path / "target",
                caller_label="fixture", prompt="sample", recheck=lambda: False, ledger=ledger,
            )
        prior, = journal.history()
        assert prior["cost_is_lower_bound"] and not prior["report_pending"]
        assert journal.recover(ledger.job)["status"] == "settled"


def test_unwritable_or_unsafe_ledger_cannot_start_a_chargeable_job(tmp_path):
    from core.llm import cc_agent as agent
    from core.sandbox import SandboxSetupError

    with _operator(tmp_path), patch("core.sandbox.run_agent_vm") as launch:
        folder = journal._directory()
        folder.chmod(0o770)
        with pytest.raises(SandboxSetupError):
            agent.run_cc_agent(
                agent.CCDispatchConfig(claude_bin=agent.GUEST_AGENT), target=tmp_path / "target",
                caller_label="fixture", prompt="sample", recheck=lambda: False,
            )
        launch.assert_not_called()
        events = [json.loads(line)["event"] for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
        assert events.count("child_token.issue") == events.count("child_token.revoke") == 1
