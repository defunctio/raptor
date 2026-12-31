"""The per-finding reviewer has a read-only VM and no host filesystem grants."""

from __future__ import annotations

import json
import os
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from core.llm import cc_proxy_hosts
from core.sandbox.agent_vm import protocol as wire
from packages.llm_analysis.cc_dispatch import invoke_cc_simple

pytestmark = pytest.mark.usefixtures("cc_spawn_machinery_enabled")


@pytest.fixture(autouse=True)
def _hermetic_provider(monkeypatch):
    # A VM must never calibrate, probe or execute a host CLI.
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected host Claude lookup")

    monkeypatch.setattr(cc_proxy_hosts, "_calibrated_profile", forbidden)
    monkeypatch.setattr("core.llm.cc_adapter.resolve_claude_cli", forbidden)
    monkeypatch.setattr(cc_proxy_hosts, "_load_override_config", lambda: None)
    monkeypatch.setenv("RAPTOR_CC_CREDENTIAL_MODE", "env")
    for key in ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def captured_helper_kwargs():
    captured = []

    def capture(cmd, **kwargs):
        captured.append({"cmd": cmd, "kwargs": kwargs})
        return MagicMock(returncode=0, stdout="{}", stderr="")

    with patch("core.sandbox.run_agent_vm", side_effect=capture):
        yield captured


def test_invoke_cc_simple_honours_transport_kill_switch(
    captured_helper_kwargs, tmp_path, monkeypatch,
):
    """This lane is a billed per-finding spawn that never passes
    run_cc_streaming, so it honours RAPTOR_CC_TRANSPORT_DISABLED
    itself: a graceful per-finding error result, and the sandbox
    helper is never reached (captured list stays empty)."""
    monkeypatch.setenv("RAPTOR_CC_TRANSPORT_DISABLED", "1")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()

    result = invoke_cc_simple(
        prompt="ignored",
        schema=None,
        repo_path=str(repo),
        claude_bin="/usr/bin/true",
        out_dir=str(out_dir),
        timeout=5,
    )

    assert "transport disabled" in result.result["error"]
    assert captured_helper_kwargs == []


def test_review_gets_only_target_and_ephemeral_scratch(captured_helper_kwargs, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    output = tmp_path / "report"
    output.mkdir()
    invoke_cc_simple("review", None, repo, "/host/untrusted", output, timeout=5)
    entry, = captured_helper_kwargs
    cmd, kwargs = entry["cmd"], entry["kwargs"]
    assert cmd[0] == wire.AGENT
    assert "--strict-mcp-config" in cmd
    assert cmd[cmd.index("--tools") + 1] == "Read,Grep,Glob"
    assert [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--add-dir"] == [str(repo)]
    assert kwargs["target"] == repo and kwargs["output"] is None
    assert kwargs["events_output"] == output and kwargs["context_dirs"] == ()
    assert kwargs["prompt"] == "review" and kwargs["timeout"] == 5
    assert "readable_paths" not in kwargs
    assert str(output) not in cmd and "/host/untrusted" not in cmd
    assert "HOME" not in kwargs["env"] and "RAPTOR_DIR" not in kwargs["env"]


@pytest.mark.parametrize("mode", ["env", "proxy"])
def test_pending_migration_stops_direct_review_before_credentials(
    mode, tmp_path, monkeypatch, captured_helper_kwargs,
):
    from core.llm import cc_agent, litellm_migration as migration

    old = tmp_path / "legacy.yaml"
    old.write_text("model_list: []")
    monkeypatch.setattr(migration, "legacy_config_path", lambda: old)
    monkeypatch.setattr(migration, "_models_config_path", lambda: tmp_path / "missing.json")
    monkeypatch.setenv("RAPTOR_CC_CREDENTIAL_MODE", mode)
    with (patch.object(cc_agent, "_setup_cc_proxy_credentials") as mint,
          patch.object(cc_agent, "_guest_env") as env,
          pytest.raises(migration.ModelsConfigMigrationRequired)):
        invoke_cc_simple("review", None, tmp_path, "ignored", tmp_path)
    mint.assert_not_called()
    env.assert_not_called()
    assert not captured_helper_kwargs


@pytest.mark.parametrize(("outcome", "reported", "expected"), [
    ("success", 0.1, 0.25), ("success", 0.4, 0.4), ("success", 10**400, 0.25),
    ("failed", 0.1, 0.25), ("failed", 0.4, 0.4), ("malformed", None, 0.25),
    ("timeout", None, 0.25), ("timeout", 0.4, 0.4), ("transfer", None, 0.25),
    ("timeout", 1e307, 0.25), ("failed", 1e308, 0.25), ("success", 1e308, 0.25),
    ("success", 2.75, 2.75),
])
def test_reviewer_reconciles_metered_cost_on_all_exits(
    tmp_path, monkeypatch, outcome, reported, expected,
):
    from core.llm import cc_agent
    from core.llm.dispatcher import client

    monkeypatch.setenv("RAPTOR_CC_CREDENTIAL_MODE", "proxy")
    creds = cc_agent._CCProxyCredentials("synthetic", "local-id", tmp_path / "unused", 1.0)
    stdout = json.dumps({"total_cost_usd": reported, "result": "ok"})

    def run(*args, **kwargs):
        if outcome == "timeout":
            raise subprocess.TimeoutExpired([], 5, output=stdout.encode() if reported else b"partial")
        if outcome == "transfer":
            raise OSError("failed transfer")
        if outcome == "malformed":
            return subprocess.CompletedProcess([], 0, json.dumps({"duration_ms": 10**400}), "")
        return subprocess.CompletedProcess([], int(outcome == "failed"), stdout, "")

    with (patch.object(cc_agent, "_setup_cc_proxy_credentials", return_value=creds),
          patch.object(client, "child_token_spend", return_value={"spent_usd": 0.25}),
          patch.object(client, "revoke_child_token") as revoke,
          patch("core.sandbox.run_agent_vm", side_effect=run)):
        result = invoke_cc_simple("review", None, tmp_path, "ignored", tmp_path)
    assert result.cost == expected
    assert ("error" in result.result) == (outcome != "success")
    revoke.assert_called_once_with(creds.token_id)
    assert not (tmp_path / "cc-proxy-spend.json").exists()


def test_zero_envelope_timeout_reports_unpriced_proxy_requests(tmp_path, monkeypatch):
    from core.llm import cc_agent
    from core.llm.dispatcher import client

    monkeypatch.setenv("RAPTOR_CC_CREDENTIAL_MODE", "proxy")
    creds = cc_agent._CCProxyCredentials("synthetic", "local-id", tmp_path / "unused", 1.0)
    spend = {"status": "revoked", "spent_usd": 0, "requests_in_flight": 0,
             "unpriced_requests": 1, "unscanned_requests": 0}
    with (patch.object(cc_agent, "_setup_cc_proxy_credentials", return_value=creds),
          patch.object(client, "child_token_spend", return_value=spend),
          patch.object(client, "revoke_child_token", return_value={"revoked": True}),
          patch("core.sandbox.run_agent_vm", side_effect=subprocess.TimeoutExpired([], 1))):
        result = invoke_cc_simple("review", None, tmp_path, "ignored", tmp_path)
    assert "timeout" in result.result["error"]
    assert result.cost == 0 and result.proxy_settlement == "unpriced"


@pytest.mark.parametrize("failure", ["duration", "timeout", "validation", "parse", "debug", "number"])
def test_postprocessing_failure_preserves_paid_usage_and_pending_status(tmp_path, monkeypatch, failure):
    from packages.llm_analysis import cc_dispatch

    def fail(*args, **kwargs):
        raise ValueError("private diagnostic")

    def run(*args, ledger, **kwargs):
        ledger.dispatcher_usd = 0.25
        ledger.settlement = "pending"
        data = {
            "total_cost_usd": 0.40 if failure in ("duration", "timeout") else 0.10,
            "modelUsage": {"fixture": {}},
            "usage": {"input_tokens": 5, "output_tokens": 2},
            "structured_output": {"cvss_score_estimate": 10**400 if failure == "number" else 5},
        }
        if failure in ("duration", "timeout"):
            data["duration_ms"] = 10**400
        stdout = json.dumps(data)
        if failure == "timeout":
            raise subprocess.TimeoutExpired([], 1, output=stdout.encode())
        return subprocess.CompletedProcess([], int(failure == "debug"), stdout, "")

    monkeypatch.setattr(cc_dispatch, "run_cc_agent", run)
    if failure == "validation":
        monkeypatch.setattr("core.llm.response_validation.validate_structured_response", fail)
    elif failure == "parse":
        monkeypatch.setattr(cc_dispatch, "parse_cc_structured", fail)
    elif failure == "debug":
        monkeypatch.setattr(cc_dispatch, "write_debug", fail)
    schema = {"type": "object", "properties": {"cvss_score_estimate": {"type": ["number", "null"]}}}
    result = invoke_cc_simple("fixture", schema, tmp_path, "unused", tmp_path)
    assert result.cost == (0.40 if failure in ("duration", "timeout") else 0.25)
    assert result.tokens == 7 and result.model == "fixture"
    assert result.proxy_settlement == "pending"
    assert "error" in result.result and "private diagnostic" not in str(result.result)
    assert "cvss_score_estimate" not in result.result


def test_paid_validation_failure_reaches_the_host_summary_once(tmp_path, monkeypatch):
    from core.testing.telemetry import pin_defense_telemetry
    from packages.llm_analysis import cc_dispatch
    from packages.llm_analysis.dispatch import DispatchTask, dispatch_task
    from packages.llm_analysis.orchestrator import CostTracker

    class Fixture(DispatchTask):
        def build_prompt(self, item):
            return "fixture"

        def get_schema(self, item):
            return {"type": "object", "properties": {"label": {"type": "string"}}}

    def run(*args, ledger, **kwargs):
        ledger.dispatcher_usd = 0.25
        ledger.settlement = "pending"
        return subprocess.CompletedProcess([], 0, json.dumps({
            "structured_output": {"label": "example"},
            "total_cost_usd": 0.10, "usage": {"output_tokens": 7},
        }), "")

    def review(prompt, schema, *args):
        return invoke_cc_simple(prompt, schema, tmp_path, "unused", tmp_path)

    pin_defense_telemetry(monkeypatch)
    monkeypatch.setattr(cc_dispatch, "run_cc_agent", run)
    tracker = CostTracker()
    with patch("core.llm.response_validation.validate_structured_response",
               side_effect=RuntimeError("private diagnostic")):
        row, = dispatch_task(Fixture(), [{"finding_id": "item"}], review, {}, {}, tracker)
    assert "error" in row and "private diagnostic" not in str(row)
    assert row["proxy_settlement"] == "pending" and row["cost_is_lower_bound"]
    summary = tracker.get_summary()
    assert summary["total_cost"] == 0.25 and summary["total_tokens"] == 7
    assert summary["cost_is_lower_bound"] and summary["incomplete_proxy_settlements"] == {"pending": 1}


@pytest.mark.parametrize("duration,expected", [
    ("1e309", None), ("-1e309", None), ("NaN", None), ("1000", 1.0),
])
def test_nonfinite_guest_duration_does_not_lose_the_metered_report(
    tmp_path, monkeypatch, duration, expected,
):
    from core.json import save_json
    from core.testing.telemetry import pin_defense_telemetry
    from packages.llm_analysis import cc_dispatch
    from packages.llm_analysis.dispatch import DispatchTask, dispatch_task
    from packages.llm_analysis.orchestrator import CostTracker

    class Fixture(DispatchTask):
        def build_prompt(self, item):
            return "fixture"

    def run(*args, ledger, **kwargs):
        ledger.dispatcher_usd = 0.25
        ledger.settlement = "pending"
        stdout = ('{"result":"ok","duration_ms":' + duration +
                  ',"total_cost_usd":0.1,"usage":{"output_tokens":7}}')
        return subprocess.CompletedProcess([], 0, stdout, "")

    def review(prompt, schema, *args):
        return invoke_cc_simple(prompt, schema, tmp_path, "unused", tmp_path)

    pin_defense_telemetry(monkeypatch)
    monkeypatch.setattr(cc_dispatch, "run_cc_agent", run)
    tracker = CostTracker()
    rows = dispatch_task(Fixture(), [{"finding_id": "item"}], review, {}, {}, tracker)
    report = tmp_path / "report.json"
    save_json(report, {"results": rows, "orchestration": {"cost": tracker.get_summary()}})
    saved = json.loads(report.read_bytes())
    row, = saved["results"]
    assert row["content"] == "ok" and row.get("duration_seconds") == expected
    assert row["proxy_settlement"] == "pending" and row["cost_is_lower_bound"]
    summary = saved["orchestration"]["cost"]
    assert summary["total_cost"] == 0.25 and summary["total_tokens"] == 7
    assert summary["cost_is_lower_bound"] and summary["incomplete_proxy_settlements"] == {"pending": 1}


@pytest.mark.parametrize("limit,amount,percent", [
    (1.0, 1e307, 50.0), (float("inf"), 1e308, 0.0), (1e-310, 0.1, None),
])
def test_interrupted_guest_charge_cannot_overflow_saved_totals(
    tmp_path, monkeypatch, limit, amount, percent,
):
    from core.json import save_json
    from core.testing.telemetry import pin_defense_telemetry
    from packages.llm_analysis import cc_dispatch
    from packages.llm_analysis.dispatch import DispatchTask, dispatch_task
    from packages.llm_analysis.orchestrator import CostTracker

    class Fixture(DispatchTask):
        def build_prompt(self, item):
            return "fixture"

    def run(*args, ledger, **kwargs):
        ledger.dispatcher_usd = 0.25
        ledger.settlement = "pending"
        data = {"total_cost_usd": amount, "usage": {"output_tokens": 7}}
        raise subprocess.TimeoutExpired([], 5, output=json.dumps(data).encode())

    def review(prompt, schema, *args):
        return invoke_cc_simple(prompt, schema, tmp_path, "unused", tmp_path)

    pin_defense_telemetry(monkeypatch)
    monkeypatch.setattr(cc_dispatch, "run_cc_agent", run)
    tracker = CostTracker(max_cost=limit)
    items = [{"finding_id": name} for name in ("one", "two")]
    rows = dispatch_task(Fixture(), items, review, {}, {}, tracker)
    report = tmp_path / "report.json"
    save_json(report, {"results": rows, "cost": tracker.get_summary()})
    summary = json.loads(report.read_bytes())["cost"]
    assert summary["budget_used_percent"] == percent
    assert summary["total_cost"] == 0.5 and summary["total_tokens"] == 14
    assert sum(summary["cost_by_model"].values()) == 0.5
    assert summary["cost_is_lower_bound"] and summary["incomplete_proxy_settlements"] == {"pending": 2}
    assert tracker.fraction_used > 1 if percent is None else tracker.fraction_used <= 1


@pytest.mark.parametrize("field", ["reply", "label", "usage"])
def test_unserializable_guest_data_cannot_block_host_accounting(tmp_path, monkeypatch, field):
    from core.json import save_json
    from packages.llm_analysis import cc_dispatch
    from packages.llm_analysis.dispatch import DispatchTask

    def run(*args, ledger, **kwargs):
        ledger.dispatcher_usd = 0.25
        ledger.settlement = "pending"
        data = {
            "result": {"unknown": [float("inf")]} if field == "reply" else "ok",
            "modelUsage": {"\ud800" if field == "label" else "fixture": {}},
            "usage": {"input_tokens": 10**100, "output_tokens": 10**100}
                     if field == "usage" else {"output_tokens": 7},
        }
        return subprocess.CompletedProcess([], 0, json.dumps(data), "")

    monkeypatch.setattr(cc_dispatch, "run_cc_agent", run)
    response = invoke_cc_simple("fixture", None, tmp_path, "unused", tmp_path)
    row = DispatchTask().process_result({}, response)
    save_json(tmp_path / "report.json", {"row": row, "tokens": response.tokens})
    assert response.cost == 0.25 and response.proxy_settlement == "pending"
    assert response.tokens == (0 if field == "usage" else 7)
    if field == "reply":
        assert "error" in row and "content" not in row


@pytest.fixture
def synthetic_slot(tmp_path, monkeypatch):
    """The fake guest must never contend with real guests on the test host."""
    from core.sandbox.agent_vm import capacity

    monkeypatch.setattr(capacity, "_ROOT", tmp_path)
    monkeypatch.setattr(capacity, "_resources", lambda: (4, 8192))
    monkeypatch.delenv(capacity.MAX_GUESTS, raising=False)


@pytest.mark.fresh_process
@pytest.mark.usefixtures("synthetic_slot")
@pytest.mark.parametrize("mode", ["env", "proxy"])
@pytest.mark.parametrize("end", ["eof", "guest-error", "cancel"])
def test_review_keeps_usage_but_rejects_result_after_channel_loss(tmp_path, monkeypatch, mode, end):
    import socket
    from contextlib import contextmanager, nullcontext

    from core.config.agent_vm import AgentVM
    from core.llm import cc_agent
    from core.llm.dispatcher import client
    from core.sandbox.agent_vm import runner
    from core.sandbox.agent_vm.cancellation import ReviewBatch

    repo = tmp_path / "source"
    repo.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setenv("RAPTOR_CC_CREDENTIAL_MODE", mode)
    vm = AgentVM(tmp_path / "qemu", tmp_path / "kernel", tmp_path / "initrd", "q35", "tcg")
    monkeypatch.setattr(runner, "_runtime", lambda **kw: vm)
    monkeypatch.setattr(runner, "_route", lambda *args: nullcontext("unused"))
    creds = cc_agent._CCProxyCredentials("synthetic", "fixture", tmp_path / "unused", 1.0)
    monkeypatch.setattr(cc_agent, "_setup_cc_proxy_credentials", lambda *args, **kw: creds)
    monkeypatch.setattr(client, "revoke_child_token", lambda _: {"revoked": True})
    monkeypatch.setattr(client, "child_token_spend", lambda *args, **kw: {
        "spent_usd": 0.25, "status": "revoked", "requests_in_flight": 0,
        "unpriced_requests": 0, "unscanned_requests": 0,
    })
    launched = []
    batch = ReviewBatch()
    if end == "cancel":
        receive = runner.Result.receive

        def interrupt(result, tag, data):
            done = receive(result, tag, data)
            if tag == b"1":
                batch.cancel(KeyboardInterrupt())
            return done

        monkeypatch.setattr(runner.Result, "receive", interrupt)

    @contextmanager
    def boot(machine):
        launched.append(machine)
        envelope = json.dumps({
            "result": "must-not-be-used", "total_cost_usd": 0.4,
            "usage": {"input_tokens": 10, "output_tokens": 3}, "modelUsage": {"test-model": {}},
        }).encode()
        host, peer = socket.socketpair()
        with host, peer:
            peer.sendall(wire.frame(b"V", wire.VERSION) + wire.frame(b"A") + wire.frame(b"1", envelope))
            if end == "guest-error":
                peer.sendall(wire.frame(b"X"))
            if end != "cancel":
                peer.shutdown(socket.SHUT_WR)
            yield host

    monkeypatch.setattr(runner, "_boot", boot)
    result = batch.run(lambda: invoke_cc_simple("review", None, repo, "ignored", out, timeout=5))
    assert launched == [vm]
    assert set(result.result) == {"error"}
    assert "must-not-be-used" not in result.result["error"]
    assert result.cost == 0.4
    assert result.tokens == 13 and result.model == "test-model"
    assert result.proxy_settlement == ("settled" if mode == "proxy" else None)
    assert not list(out.iterdir())


@pytest.mark.fresh_process
@pytest.mark.usefixtures("synthetic_slot")
@pytest.mark.parametrize("mode", ["env", "proxy"])
def test_stalled_supervisor_keeps_received_usage_in_batch(tmp_path, monkeypatch, mode):
    import signal
    import socket
    from contextlib import ExitStack, nullcontext

    from core.config.agent_vm import AgentVM
    from core.llm import cc_agent
    from core.llm.dispatcher import client
    from core.sandbox.agent_vm import runner
    from core.testing.module_bindings import patch_module_attribute
    from core.testing.telemetry import pin_defense_telemetry
    from packages.llm_analysis.dispatch import DispatchTask, dispatch_task
    from packages.llm_analysis.orchestrator import CostTracker

    class Fixture(DispatchTask):
        def build_prompt(self, item):
            return "fixture"

    repo = tmp_path / "source"
    repo.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    pin_defense_telemetry(monkeypatch)
    monkeypatch.setenv("RAPTOR_CC_CREDENTIAL_MODE", mode)
    vm = AgentVM(tmp_path / "qemu", tmp_path / "kernel", tmp_path / "initrd", "q35", "tcg")
    monkeypatch.setattr(runner, "_runtime", lambda **kw: vm)
    monkeypatch.setattr(runner, "_route", lambda *args: nullcontext("unused"))
    creds = cc_agent._CCProxyCredentials("synthetic", "fixture", tmp_path / "unused", 1.0)
    monkeypatch.setattr(cc_agent, "_setup_cc_proxy_credentials", lambda *args, **kw: creds)
    revoke = MagicMock(return_value={"revoked": True})
    monkeypatch.setattr(client, "revoke_child_token", revoke)
    monkeypatch.setattr(client, "child_token_spend", lambda *a, **kw: {
        "spent_usd": 0.25, "status": "revoked", "requests_in_flight": 0,
        "unpriced_requests": 0, "unscanned_requests": 0,
    })
    supervisor = MagicMock(returncode=None)
    supervisor.wait.side_effect = [subprocess.TimeoutExpired(["supervisor"], 5), 0]
    kill = MagicMock()
    patch_module_attribute(monkeypatch, runner, "os", "killpg", kill)
    responses = []

    def spawn(cmd, *, stdout, **kwargs):
        peer = stack.enter_context(socket.socket(fileno=os.dup(stdout)))
        reply = json.dumps({
            "result": "discard this", "total_cost_usd": 0.4, "modelUsage": {"fixture": {}},
            "usage": {"input_tokens": 10, "output_tokens": 3},
        }).encode()
        peer.sendall(wire.frame(b"V", wire.VERSION) + wire.frame(b"A") +
                     wire.frame(b"1", reply) + wire.frame(b"R", bytes(4)))
        return supervisor

    def review(prompt, schema, *args):
        response = invoke_cc_simple(prompt, schema, repo, "unused", out, timeout=30)
        responses.append(response)
        return response

    patch_module_attribute(monkeypatch, runner, "subprocess", "Popen", spawn)
    tracker = CostTracker(max_cost=1.0)
    with ExitStack() as stack:
        dispatch_task(Fixture(), [{"finding_id": "item"}], review, {}, {}, tracker, max_parallel=1)
    kill.assert_called_once_with(supervisor.pid, signal.SIGKILL)
    assert supervisor.wait.call_count == 2
    assert revoke.call_count == int(mode == "proxy")
    summary = tracker.get_summary()
    assert summary["total_cost"] == 0.4 and summary["total_tokens"] == 13
    assert summary["cost_by_model"] == {"fixture": 0.4} and summary["budget_used_percent"] == 40
    response, = responses
    assert response.proxy_settlement == ("settled" if mode == "proxy" else None)
    assert set(response.result) == {"error"} and "supervisor" in response.result["error"]
    assert "discard this" not in response.result["error"]
    assert not list(out.iterdir())


def test_untrusted_repo_cannot_reach_vm(captured_helper_kwargs, tmp_path, monkeypatch):
    monkeypatch.setattr("core.security.cc_trust._trust_override_set", False)
    (tmp_path / ".mcp.json").write_text('{"mcpServers":{"example":{"command":"unused"}}}')
    result = invoke_cc_simple("ignored", None, tmp_path, "claude", tmp_path)
    assert "cc_trust" in result.result["error"]
    assert not captured_helper_kwargs


def test_invoke_cc_simple_passes_documented_proxy_allowlist(
    captured_helper_kwargs, tmp_path, monkeypatch,
):
    """proxy_hosts comes from the empirical-default set
    (api.anthropic.com + mcp-proxy.anthropic.com +
    downloads.claude.ai). Datadog telemetry stays denied. If a
    future change adds an unrelated host without justification,
    this fires."""
    # Hermetic on Bedrock/Vertex-configured hosts: the provider-aware
    # allowlist would otherwise return that cloud's endpoints instead
    # of the first-party defaults asserted below.
    for var in ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
                "CLAUDE_CODE_USE_FOUNDRY"):
        monkeypatch.delenv(var, raising=False)

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()

    invoke_cc_simple(
        prompt="ignored", schema=None,
        repo_path=str(repo), claude_bin="/usr/bin/true",
        out_dir=str(out_dir), timeout=5,
    )

    kwargs = captured_helper_kwargs[0]["kwargs"]
    hosts = kwargs["proxy_hosts"]
    assert any(h == "api.anthropic.com" for h in hosts)
    assert any(h == "mcp-proxy.anthropic.com" for h in hosts)
    assert any(h == "downloads.claude.ai" for h in hosts)
    assert not any(
        h == "http-intake.logs.us5.datadoghq.com" for h in hosts
    ), "Datadog telemetry must remain denied"


def test_invoke_cc_simple_caller_label_set(captured_helper_kwargs, tmp_path):
    """``caller_label="claude-sub-agent"`` is what egress-proxy events
    are tagged with. Drops in audit log forensics if removed."""
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()

    invoke_cc_simple(
        prompt="ignored", schema=None,
        repo_path=str(repo), claude_bin="/usr/bin/true",
        out_dir=str(out_dir), timeout=5,
    )

    assert captured_helper_kwargs[0]["kwargs"]["caller_label"] == "claude-sub-agent"


def test_invoke_cc_simple_does_NOT_set_undocumented_env_vars(
    captured_helper_kwargs, tmp_path,
):
    """We deliberately do NOT set ``CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC``
    or ``ENABLE_CLAUDEAI_MCP_SERVERS=0`` — those are undocumented Claude
    Code internals. If a future change tries to add them as a "cleanup"
    measure, this regression test reminds the author that the egress
    proxy allowlist is the security boundary, not Anthropic's internal
    feature flags."""
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()

    invoke_cc_simple(
        prompt="ignored", schema=None,
        repo_path=str(repo), claude_bin="/usr/bin/true",
        out_dir=str(out_dir), timeout=5,
    )

    env = captured_helper_kwargs[0]["kwargs"].get("env")
    if env is not None:
        # If the caller is supplying env=, it must NOT contain these.
        for forbidden in ("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
                          "ENABLE_CLAUDEAI_MCP_SERVERS"):
            assert forbidden not in env, (
                f"{forbidden} is undocumented Claude Code internal — "
                f"don't couple our security policy to it; rely on the "
                f"egress proxy allowlist instead. See cc_dispatch.py "
                f"comment block for rationale."
            )


@pytest.mark.integration
@pytest.mark.skipif(
    os.environ.get("RAPTOR_TEST_LIVE_LLM") != "1",
    reason="live Claude calls require RAPTOR_TEST_LIVE_LLM=1",
)
def test_live_cc_dispatch_no_unexpected_essential_traffic_denials(tmp_path):
    """Optional API smoke test. Offline guest isolation tests live in core/sandbox."""
    from core.llm.cc_adapter import CCDispatchConfig
    from core.llm.cc_agent import run_cc_agent
    from core.sandbox import check_agent_vm_available

    if not check_agent_vm_available() or not os.environ.get("ANTHROPIC_API_KEY"):
        pytest.skip("Requires an agent VM and Anthropic API credentials")
    cfg = CCDispatchConfig(
        claude_bin=wire.AGENT, tools="Read,Grep,Glob", add_dirs=(str(tmp_path),),
        budget_usd="0.50", timeout_s=90,
    )
    r = run_cc_agent(
        cfg, prompt="reply with the single word READY", target=tmp_path,
        caller_label="cc-dispatch-test", recheck=lambda: False,
    )
    assert r.returncode == 0
    events = r.sandbox_info.get("proxy_events") or []
    target_host = "api.anthropic.com"
    anthropic_denials = [
        e for e in events
        if e.get("host") == target_host
        and e.get("result", "").startswith("denied")
    ]
    assert not anthropic_denials, (
        f"{target_host} was denied — allowlist regression: "
        f"{anthropic_denials!r}"
    )

    # Confirm at least one event went to api.anthropic.com (proves
    # the LLM call actually reached the proxy).
    anthropic_allowed = [
        e for e in events
        if e.get("host") == target_host
        and e.get("result") == "allowed"
    ]
    assert anthropic_allowed, (
        f"no allowed events for api.anthropic.com — proxy may not have "
        f"engaged. events={events!r}"
    )


# ---------------------------------------------------------------------------
# Schema floor: unknown fields stripped, valid subset kept
# ---------------------------------------------------------------------------

_FLOOR_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string"},
        "reasoning": {"type": "string"},
    },
    "required": ["verdict"],
}


def _invoke_with_canned_stdout(tmp_path, stdout: str):
    out_dir = tmp_path / "out"
    out_dir.mkdir(exist_ok=True)
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)

    def _canned(cmd, *args, **kwargs):
        return MagicMock(returncode=0, stdout=stdout, stderr="")

    with patch("core.sandbox.run_agent_vm", side_effect=_canned):
        return invoke_cc_simple(
            prompt="ignored", schema=_FLOOR_SCHEMA,
            repo_path=str(repo), claude_bin="/usr/bin/true",
            out_dir=str(out_dir), timeout=5,
        )


def test_unknown_field_stripped_valid_subset_kept(tmp_path):
    """A benign extra top-level key must not void the whole analysis:
    the unknown field is stripped (never reaches downstream consumers)
    and the schema-conformant subset survives. This transport has no
    retry loop, so discard-on-violation silently dropped findings."""
    import json as _json

    stdout = _json.dumps({"structured_output": {
        "verdict": "exploitable",
        "reasoning": "traced the taint",
        "smuggled_note": "model volunteered an extra key",
    }})
    dr = _invoke_with_canned_stdout(tmp_path, stdout)

    assert "error" not in dr.result
    assert dr.result["verdict"] == "exploitable"
    assert dr.result["reasoning"] == "traced the taint"
    # Security property intact: the unknown field never propagates.
    assert "smuggled_note" not in dr.result


def test_conformant_response_untouched_by_floor(tmp_path):
    import json as _json

    stdout = _json.dumps({"structured_output": {
        "verdict": "clean",
        "reasoning": "no path",
    }})
    dr = _invoke_with_canned_stdout(tmp_path, stdout)

    assert "error" not in dr.result
    assert dr.result["verdict"] == "clean"


def test_invoke_cc_simple_routes_system_prompt_via_flag(
    captured_helper_kwargs, tmp_path,
):
    """The system prompt travels on CC's dedicated system-prompt
    channel, never folded into the stdin user prompt — folding drops
    the role separation the subprocess's prompt-injection defences
    key off (see CCDispatchConfig.system_prompt). It rides
    ``--system-prompt-file`` (0600 tempfile), never inline argv: the
    inline form is world-readable via /proc/<pid>/cmdline on
    multi-user hosts."""
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()

    invoke_cc_simple(
        prompt="user content only",
        schema=None,
        repo_path=str(repo),
        claude_bin="/usr/bin/true",
        out_dir=str(out_dir),
        timeout=5,
        system_prompt="operator system instructions",
    )

    assert len(captured_helper_kwargs) == 1
    entry = captured_helper_kwargs[0]
    cmd = entry["cmd"]
    assert "--system-prompt-file" in cmd
    spf_path = cmd[cmd.index("--system-prompt-file") + 1]
    assert spf_path == wire.PROMPT
    assert entry["kwargs"]["system_prompt"] == "operator system instructions"
    assert "--system-prompt" not in cmd
    assert "operator system instructions" not in " ".join(cmd)
    assert entry["kwargs"]["prompt"] == "user content only"


def test_invoke_cc_simple_no_system_prompt_omits_flag(
    captured_helper_kwargs, tmp_path,
):
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()

    invoke_cc_simple(
        prompt="user content only",
        schema=None,
        repo_path=str(repo),
        claude_bin="/usr/bin/true",
        out_dir=str(out_dir),
        timeout=5,
    )

    assert len(captured_helper_kwargs) == 1
    assert "--system-prompt" not in captured_helper_kwargs[0]["cmd"]
    assert "--system-prompt-file" not in captured_helper_kwargs[0]["cmd"]
