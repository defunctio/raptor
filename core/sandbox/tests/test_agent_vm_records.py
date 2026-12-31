"""Synthetic delegation metadata and export boundaries. No provider or guest."""

import json
import subprocess
from concurrent.futures import CancelledError
from unittest.mock import patch

import pytest

from core.llm import cc_agent
from core.sandbox.agent_vm import records
from core.sandbox.errors import AgentVMExecutionError, SandboxSetupError
from core.sandbox.tests.test_agent_vm_policy import _operator


@pytest.mark.parametrize("capture,stream,expected", [
    (True, False, "unavailable"), (False, True, "unavailable"), (False, False, "settled"),
])
def test_run_record_reflects_outstanding_report_at_return(tmp_path, capture, stream, expected):
    ledger = cc_agent.AgentSpend()
    result = subprocess.CompletedProcess([], 0, "", "")
    result.sandbox_info = {}
    with _operator(tmp_path), patch("core.sandbox.run_agent_vm", return_value=result):
        cc_agent.run_cc_agent(
            cc_agent.CCDispatchConfig(claude_bin=cc_agent.GUEST_AGENT, capture_json_envelope=capture,
                                      stream_json=stream),
            target=tmp_path, prompt="fixture", caller_label="fixture", recheck=lambda: False, ledger=ledger,
        )
        assert ledger.settlement == ledger.vm_record["settlement"] == expected
        assert result.sandbox_info["vm_record"]["settlement"] == expected
        if capture or stream:
            assert ledger.reconcile() == 0 and ledger.settlement == "settled"
            assert ledger.vm_record["settlement"] == expected


@pytest.mark.parametrize("result,reason", [
    (0, "completed"), (1, "nonzero"), (CancelledError(), "cancelled"),
    (SandboxSetupError("fixture-private"), "setup_error"),
    (AgentVMExecutionError("fixture-private"), "execution_error"),
    (subprocess.TimeoutExpired("fixture-private", 4), "timeout"),
])
def test_allowlisted_record_and_partial_settlement(tmp_path, result, reason):
    ledger = cc_agent.AgentSpend()
    captured = []

    def backend(cmd, **kwargs):
        trace = records.current()
        assert trace.policy == "dispatcher-only"
        trace.move("booting")
        if reason == "setup_error":
            raise result
        trace.sent(b"J", b"fixture-private")
        trace.sent(b"F", str(tmp_path).encode())
        trace.sent(b"B", b"fixture-private")
        trace.transferred = True
        trace.move("running")
        trace.cleanup = "reaped"
        captured.append(kwargs["env"]["ANTHROPIC_AUTH_TOKEN"])
        if isinstance(result, BaseException):
            raise result
        done = subprocess.CompletedProcess(cmd, result, "fixture-private", "")
        done.sandbox_info = {}
        return done

    original = cc_agent._settle_cc_proxy_credentials

    def settle(*args):
        booked = original(*args)
        booked.settlement = "pending"
        return booked

    with (_operator(tmp_path), patch("core.sandbox.run_agent_vm", backend),
          patch.object(cc_agent, "_settle_cc_proxy_credentials", settle)):
        def run():
            return cc_agent.run_cc_agent(
                cc_agent.CCDispatchConfig(claude_bin=cc_agent.GUEST_AGENT, timeout_s=60),
                target=tmp_path, prompt="fixture-private", caller_label="fixture-private",
                recheck=lambda: False, ledger=ledger,
            )

        if isinstance(result, BaseException):
            with pytest.raises(type(result)) as failure:
                run()
            assert failure.value is result
        else:
            done = run()
            assert done.sandbox_info["vm_record"] == records.export(ledger.vm_record)
    assert records.current() is None
    record = ledger.vm_record
    assert record["exit_reason"] == reason and record["settlement"] == "pending"
    assert record["durations_ns"]["settling"] > 0
    assert record["cleanup"] == ("not_started" if reason == "setup_error" else "reaped")
    assert (record["input_sha256"] is None) == (reason == "setup_error")
    assert all(value not in json.dumps(record) for value in [*captured, "fixture-private", str(tmp_path)])
    public = records.export({**record, "extension": "fixture-private"})
    assert not {"image_revision", "signed_manifest_sha256", "input_sha256", "extension"} & public.keys()
    assert "fixture-private" not in json.dumps(public)


@pytest.mark.parametrize("key,value", [
    ("schema", True), ("schema", 2), ("settlement", "private"), ("input_bytes", -1),
    ("output_bytes", True), ("credential_policy", "private"), ("exit_reason", "private"),
])
def test_unknown_status_and_malformed_metrics_cannot_be_exported(key, value):
    data = records.Trace().finish("completed")
    with pytest.raises(ValueError):
        records.export({**data, key: value})


def test_digest_excludes_request_and_file_paths_and_preserves_body_boundaries():
    def digest(label, parts):
        trace = records.Trace()
        trace.sent(b"J", label)
        for part in parts:
            trace.sent(b"F", label)
            trace.sent(b"B", part)
        trace.transferred = True
        record = trace.finish("completed")
        assert record["input_bytes"] == 3
        return record["input_sha256"]
    assert digest(b"a", [b"a", b"bc"]) == digest(b"b", [b"a", b"bc"])
    assert digest(b"a", [b"a", b"bc"]) != digest(b"a", [b"ab", b"c"])
