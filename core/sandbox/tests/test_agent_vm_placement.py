"""Refuse remote placement. Exercise only local, synthetic connection failures."""

import json
import os
import socket
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from core.config import RaptorConfig
from core.config import agent_vm as config
from core.llm import cc_agent as agent
from core.llm.dispatcher import client, spawn
from core.llm.dispatcher import vm_settlement as journal
from core.sandbox.agent_vm import capacity, credentials, records, runner
from core.sandbox.agent_vm import protocol as wire
from core.sandbox.errors import AgentVMExecutionError, SandboxSetupError
from core.sandbox.tests.test_agent_vm import _DONE, _READY
from core.sandbox.tests.test_agent_vm import image as image
from core.sandbox.tests.test_agent_vm import machine as machine
from core.sandbox.tests.test_agent_vm_native import guest as guest
from core.sandbox.tests.test_agent_vm_policy import _operator
from vm.agent import acceptance, benchmark, doctor, firecracker_check


def _blocked(*args, **kwargs):
    pytest.fail("Nonlocal selection reached a local resource")


@pytest.mark.parametrize("placement", ["remote", "", " local", "LOCAL", "private-fixture"])
@pytest.mark.parametrize("backend", ["qemu", "firecracker", "unknown"])
def test_placement_refused_before_runtime_or_service_selection(tmp_path, monkeypatch, placement, backend):
    monkeypatch.setenv(config.PLACEMENT, placement)
    monkeypatch.setenv(config.BACKEND, backend)
    for owner, name in (
        (config.AgentVM, "host_hypervisor"), (config.AgentVM, "host_platform"),
        (config.AgentVM, "image_files"), (firecracker_check, "prerequisites"),
        (doctor, "_credential_route"), (agent, "_guest_models"), (agent, "_setup_cc_proxy_credentials"),
        (credentials, "checked_environment"), (capacity, "reserve"),
        (runner, "_route"), (runner, "_boot"), (acceptance, "_hypervisor"),
    ):
        monkeypatch.setattr(owner, name, _blocked)
    report = doctor.diagnose(probe=True)
    assert report["status"] == report["boot"] == "blocked"
    assert report["placement"] == ("remote" if placement == "remote" else "invalid")
    assert report["checks"] == {"placement": "blocked", "backend": "skipped"}
    assert report["architecture"] is report["accelerator"] is None
    assert report["credential_route"] == report["credential_policy"] == "skipped"
    assert report["vm_slot_limit"] == 0

    monkeypatch.setattr(acceptance, "_trusted", lambda _: True)
    monkeypatch.setattr(sys, "path", list(sys.path))
    assert acceptance.run("a" * 40, emulated=True)["reason"] == "placement_blocked"
    assert benchmark.run("a" * 40, 1, False, None)["status"] == "refused"
    assert not runner.check_agent_vm_available()
    with pytest.raises(config.PlacementError):
        config.AgentVM.discover()
    with pytest.raises(SandboxSetupError, match="dispatch is blocked"):
        runner.check_guest_boot()
    with pytest.raises(SandboxSetupError, match="dispatch is blocked"):
        runner.run_agent_vm(
            [wire.AGENT], target=tmp_path, env={}, prompt="offline", timeout=5,
            proxy_hosts=[], caller_label="fixture",
        )
    ledger = agent.AgentSpend()
    with pytest.raises(SandboxSetupError, match="dispatch is blocked") as failure:
        agent.run_cc_agent(
            agent.CCDispatchConfig(claude_bin=agent.GUEST_AGENT), target=tmp_path,
            prompt="offline", caller_label="fixture", recheck=lambda: False, ledger=ledger,
        )
    record = ledger.vm_record
    assert record["placement"] is record["runtime"] is record["protocol"] is None
    assert record["settlement"] == record["cleanup"] == "not_started"
    assert ledger.job is None
    assert "private-fixture" not in json.dumps([report, record, str(failure.value)])


@pytest.mark.parametrize("placement", ["local", "remote", "private-fixture", ""])
@pytest.mark.parametrize("reduced", [True, False])
def test_dispatcher_preserves_operator_placement(monkeypatch, placement, reduced):
    monkeypatch.setenv(config.PLACEMENT, placement)
    assert RaptorConfig.llm_routing_env()[config.PLACEMENT] == placement
    popen = Mock()
    monkeypatch.setattr(spawn, "subprocess", SimpleNamespace(Popen=popen))
    dispatcher = SimpleNamespace(allocate_worker=lambda **kw: ("unused", os.open(os.devnull, os.O_RDONLY)))
    env = {config.PLACEMENT: "local" if placement != "local" else "remote"} if reduced else None
    spawn.spawn_worker(dispatcher, ["unused"], label="fixture", env=env)
    assert popen.call_args.kwargs["env"][config.PLACEMENT] == placement


@pytest.mark.parametrize("key", [config.BACKEND, config.PLACEMENT])
@pytest.mark.parametrize("mandatory", [False, True])
def test_guest_environment_cannot_request_or_carry_host_routing(tmp_path, key, mandatory, monkeypatch):
    monkeypatch.setenv(credentials.POLICY, "dispatcher-only" if mandatory else "allow-standalone")
    env = {key: "private-fixture"}
    with credentials.admitted(tmp_path, env), pytest.raises(SandboxSetupError, match="host-only") as blocked:
        credentials.checked_environment(tmp_path, env, [])
    assert "private-fixture" not in str(blocked.value)
    with pytest.raises(SandboxSetupError, match="host-only"):
        credentials.checked_environment(None, env, [])


def test_guest_cannot_add_a_setting_after_validation(monkeypatch):
    monkeypatch.setenv(credentials.POLICY, "allow-standalone")
    env = {"USER": "fixture"}
    checked = credentials.checked_environment(None, env, [])
    env[config.PLACEMENT] = "remote"
    assert checked == {"USER": "fixture"}


@pytest.mark.parametrize("placement", [None, "local"])
def test_local_default_and_explicit_placement_are_equivalent(image, monkeypatch, placement):
    if placement is None:
        monkeypatch.delenv(config.PLACEMENT, raising=False)
    else:
        monkeypatch.setenv(config.PLACEMENT, placement)
    assert config.requested_placement() == "local"
    assert runner.check_agent_vm_available()
    vm = config.AgentVM.discover()
    monkeypatch.setenv(config.PLACEMENT, "remote")
    with pytest.raises(SandboxSetupError, match="Remote placement"):
        runner._command(vm)


def _interrupt(monkeypatch, root, target, point):
    """Use a real local dispatcher. Lose the first settlement response and recover twice."""
    config_for_guest = agent.CCDispatchConfig(
        claude_bin=agent.GUEST_AGENT, add_dirs=(str(target),), timeout_s=210, system_prompt="probe role",
    )
    grants, channels = [], []
    expect, sent, received = runner._expect, records.Trace.sent, records.Trace.received

    def disconnect():
        channels[0].shutdown(socket.SHUT_RD)
        raise ConnectionResetError("private-fixture")

    def watch(sock, deadline, expected):
        expect(sock, deadline, expected)
        if expected == wire.frame(b"V", wire.VERSION):
            channels.append(sock)
        elif point == "before" and expected == wire.frame(b"A"):
            disconnect()

    def count(trace, tag, data):
        sent(trace, tag, data)
        if tag == b"G":
            grants.append(tag)

    def observe(trace, length):
        received(trace, length)
        if point == "after" and length:
            disconnect()

    def recheck():
        if point == "policy":
            os.environ[config.PLACEMENT] = "remote"
        elif point == "grant":
            # The guest has acknowledged its inputs and is waiting for G.
            # Keep the write side open so the grant can succeed, then make
            # the real relay observe EOF instead of a result.
            channels[0].shutdown(socket.SHUT_RD)
        return False

    monkeypatch.setattr(runner, "_expect", watch)
    monkeypatch.setattr(records.Trace, "sent", count)
    monkeypatch.setattr(records.Trace, "received", observe)
    ledger = agent.AgentSpend()
    committed = point in ("grant", "after")
    error = AgentVMExecutionError if committed else SandboxSetupError
    with _operator(root):
        os.environ[config.PLACEMENT] = "local"
        with (patch.object(client, "child_token_spend", side_effect=OSError("offline")),
              pytest.raises(error) as failure):
            agent.run_cc_agent(
                config_for_guest, prompt="offline review", target=target, caller_label="fixture",
                ledger=ledger, recheck=recheck,
            )
        assert ledger.job and ledger.settlement == "unavailable"
        record = ledger.vm_record
        assert record["placement"] == "local" and record["accelerator"] != "unknown"
        assert record["exit_reason"] == ("execution_error" if committed else "setup_error")
        assert "private-fixture" not in str(failure.value) + json.dumps(record)
        if point == "after":
            assert record["output_bytes"] > 0 and b"review probe" in failure.value.stdout
        elif point == "grant":
            assert record["output_bytes"] == 0 and "lost VM connection" in str(failure.value)
        elif point == "policy":
            assert "Remote placement" in str(failure.value)
        else:
            assert "ConnectionResetError" in str(failure.value)
        assert not capacity.supervisor_fds()
        with capacity.reserve(time.monotonic() + 10):
            pass
        with patch("core.sandbox.run_agent_vm", _blocked):
            first = journal.recover(ledger.job)
            assert first["report_pending"] is committed
            assert first["cost_is_lower_bound"] is committed
            if committed:
                # The dispatcher can drain before the caller processes a
                # partial response. Use the same accounting path as a review.
                from packages.llm_analysis.cc_dispatch import _envelope_usage

                assert first["status"] == "unavailable"
                _, charge = _envelope_usage(failure.value.stdout, "", ledger)
                assert charge == 0
            for _ in range(2):
                summary = journal.recover(ledger.job)
                assert summary["status"] == "settled" and not summary["cost_is_lower_bound"]
                assert summary["reconciled_usd"] == summary["increase_usd"] == 0
        booking, = journal.history()
        assert booking["job"] == ledger.job and booking["status"] == "settled"
        events = [json.loads(row)["event"] for row in (root / "audit.jsonl").read_text().splitlines()]
        assert events.count("child_token.issue") == 1 and "child_token.revoke" in events
    assert len(channels) == 1 and channels[0].fileno() == -1
    assert grants == ([b"G"] if committed else [])
    return record


@pytest.mark.fresh_process
@pytest.mark.parametrize("point", ["before", "policy", "grant", "after"])
def test_local_channel_loss_never_replays_a_job(machine, monkeypatch, tmp_path, point):
    vm = config.AgentVM.discover()
    monkeypatch.setattr(runner, "_runtime", lambda **kw: vm)
    machine.reply = _READY if point == "grant" else _READY + wire.frame(b"1", b"review probe") + _DONE
    _interrupt(monkeypatch, tmp_path, machine.target, point)
    assert machine.stopped
    assert [tag for tag, _ in machine.received].count(b"G") == int(point in ("grant", "after"))
    env = json.loads(machine.received[0][1])["env"]
    assert not {config.BACKEND, config.PLACEMENT}.intersection(env)


@pytest.mark.integration
@pytest.mark.fresh_process
@pytest.mark.usefixtures("guest")
@pytest.mark.parametrize("point", ["before", "policy", "grant", "after"])
def test_probe_disconnect_and_recovery(monkeypatch, tmp_path, point):
    """A single probe-only boot, with the real supervisor and no provider."""
    record = _interrupt(monkeypatch, tmp_path, tmp_path / "target", point)
    assert record["cleanup"] == "reaped"
