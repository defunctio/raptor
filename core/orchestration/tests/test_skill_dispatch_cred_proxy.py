"""Credential-proxy wiring in the shared skill-dispatch runner.

Covers the RAPTOR_CC_CREDENTIAL_MODE knob, the fail-fast mint
preconditions, routing over the virtio relay, and post-run settlement
(max-of-ledgers reconcile + revoke + spend artifact). Hermetic: the
dispatcher client calls are monkeypatched; no sandbox, no LLM.
"""

from __future__ import annotations

import json
import socket
import tempfile
from pathlib import Path

import pytest

import core.orchestration.skill_dispatch as sd
from core.llm import cc_agent as agent
from core.sandbox import SandboxSetupError

# Dispatch here is stubbed/mocked — pass wiring is under test, so the
# transport kill switch the root conftest sets is cleared for this
# module.
pytestmark = pytest.mark.usefixtures("cc_spawn_machinery_enabled")


class TestCredentialModeKnob:

    def test_default_tracks_the_dispatcher_route(self, monkeypatch):
        monkeypatch.delenv("RAPTOR_LLM_SOCKET", raising=False)
        monkeypatch.delenv(agent._CC_CREDENTIAL_MODE_ENV, raising=False)
        assert agent._cc_credential_mode() == "env"
        monkeypatch.setenv("RAPTOR_LLM_SOCKET", "/tmp/llm.sock")
        assert agent._cc_credential_mode() == "proxy"

    def test_unknown_mode_never_discloses_provider_credentials(self, monkeypatch):
        monkeypatch.setenv(agent._CC_CREDENTIAL_MODE_ENV, "invalid")
        with pytest.raises(SandboxSetupError):
            agent._cc_credential_mode()

    @pytest.mark.parametrize("raw,expected", [
        ("env", "env"),
        ("proxy", "proxy"),
        ("PROXY", "proxy"),
        ("  proxy  ", "proxy"),
        ("", "env"),
    ])
    def test_resolution(self, monkeypatch, raw, expected):
        monkeypatch.delenv("RAPTOR_LLM_SOCKET", raising=False)
        monkeypatch.setenv(agent._CC_CREDENTIAL_MODE_ENV, raw)
        assert agent._cc_credential_mode() == expected


@pytest.fixture
def child_route(monkeypatch):
    with tempfile.TemporaryDirectory(dir="/tmp") as directory, socket.socket(socket.AF_UNIX) as sock:
        child = Path(directory) / "llm-child.sock"
        sock.bind(str(child))
        monkeypatch.setenv("RAPTOR_LLM_SOCKET", str(child.with_name("llm.sock")))
        for key in (*agent._MODEL_VARS, "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY"):
            monkeypatch.delenv(key, raising=False)
        yield child


class TestProxyCredentialSetup:
    @pytest.mark.parametrize(("variables", "explicit", "primary", "fallback", "scope"), [
        ({"RAPTOR_CC_MODEL": "  primary  "}, None, "primary", None, ["primary"]),
        ({"RAPTOR_CC_FALLBACK_MODEL": "backup"}, None, None, "backup", None),
        ({"ANTHROPIC_SMALL_FAST_MODEL": "fast"}, None, None, None, None),
        ({"ANTHROPIC_MODEL": "default", "RAPTOR_CC_MODEL": "override",
          "RAPTOR_CC_FALLBACK_MODEL": "backup"}, None, "override", "backup", ["override", "backup"]),
        ({"RAPTOR_CC_MODEL": "override"}, "direct", "direct", None, ["direct"]),
        ({"ANTHROPIC_MODEL": "default", "ANTHROPIC_SMALL_FAST_MODEL": "fast"},
         None, "default", None, ["default", "fast"]),
        ({"CLAUDE_CODE_USE_BEDROCK": "1", "RAPTOR_CC_MODEL": "us.anthropic.claude-opus-4-8",
          "RAPTOR_CC_FALLBACK_MODEL": "us.anthropic.claude-sonnet-4-6"}, None,
         "anthropic.claude-opus-4-8", "anthropic.claude-sonnet-4-6",
         ["anthropic.claude-opus-4-8", "anthropic.claude-sonnet-4-6"]),
    ])
    def test_actual_command_matches_scoped_models(
        self, variables, explicit, primary, fallback, scope, monkeypatch, child_route, tmp_path,
    ):
        from unittest.mock import Mock

        from core.llm.dispatcher import client

        monkeypatch.delenv("RAPTOR_NO_CLAUDE", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_USE_BEDROCK", raising=False)
        monkeypatch.setenv(agent._CC_CREDENTIAL_MODE_ENV, "proxy")
        for key, value in variables.items():
            monkeypatch.setenv(key, value)
        mint = Mock(return_value={"token": "synthetic", "token_id": "id"})
        vm = Mock()
        monkeypatch.setattr(client, "mint_child_token", mint)
        monkeypatch.setattr(agent, "_settle_cc_proxy_credentials", Mock())
        monkeypatch.setattr("core.sandbox.run_agent_vm", vm)
        config = agent.CCDispatchConfig(claude_bin=agent.GUEST_AGENT, model=explicit)
        agent.run_cc_agent(config, target=tmp_path, prompt="test", caller_label="test",
                           recheck=lambda: False)
        cmd, = vm.call_args.args
        assert (cmd[cmd.index("--model") + 1] if "--model" in cmd else None) == primary
        assert (cmd[cmd.index("--fallback-model") + 1] if "--fallback-model" in cmd else None) == fallback
        assert vm.call_args.kwargs["env"].get("ANTHROPIC_MODEL") == primary
        assert mint.call_args.kwargs["models"] == scope

    def test_requires_dispatcher_route(self, monkeypatch):
        monkeypatch.delenv("RAPTOR_LLM_SOCKET", raising=False)
        with pytest.raises(RuntimeError, match="RAPTOR_LLM_SOCKET"):
            agent._setup_cc_proxy_credentials("5.00", 900, "test")

    def test_refuses_worker_socket_alias(self, child_route, monkeypatch):
        child_route.rename(child_route.with_name("llm.sock"))
        child_route.symlink_to("llm.sock")
        with pytest.raises(RuntimeError, match="child-plane"):
            agent._setup_cc_proxy_credentials("5.00", 900, "test")

    def test_mints_and_derives_route(self, monkeypatch, child_route):
        monkeypatch.delenv("CLAUDE_CODE_USE_BEDROCK", raising=False)
        monkeypatch.setenv("ANTHROPIC_MODEL", "claude-opus-4-8")
        monkeypatch.delenv("ANTHROPIC_SMALL_FAST_MODEL", raising=False)
        monkeypatch.delenv("RAPTOR_CC_MODEL", raising=False)
        monkeypatch.delenv("RAPTOR_CC_FALLBACK_MODEL", raising=False)
        captured: dict = {}

        def _fake_mint(**kwargs):
            captured.update(kwargs)
            return {"token": "tok-secret", "token_id": "tid123",
                    "expires_at": 0, "budget_usd": kwargs["budget_usd"],
                    "request_budget": 1000}

        import core.llm.dispatcher.client as client_mod
        monkeypatch.setattr(client_mod, "mint_child_token", _fake_mint)
        creds = agent._setup_cc_proxy_credentials(
            "5.00", 900, "prepass", models=["claude-opus-4-8"],
        )
        assert creds.token == "tok-secret"
        assert creds.token_id == "tid123"
        assert creds.child_socket == child_route
        assert creds.token not in repr(creds)
        env = agent._guest_env(creds, skill=False)
        assert env["ANTHROPIC_BASE_URL"] == agent._ORIGIN + "/anthropic"
        assert captured["budget_usd"] == 5.0
        assert captured["models"] == ["claude-opus-4-8"]
        # TTL sized to the pass timeout plus slack.
        assert captured["ttl_s"] == 900 + 600
        assert captured["label"] == "prepass"

    def test_bedrock_install_same_origin(self, monkeypatch, child_route):
        """Route selection lives in cc_subprocess_env (it follows the
        CLI's backend mode) — the mint side always hands out the
        gateway origin, Bedrock install or not."""
        monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
        import core.llm.dispatcher.client as client_mod
        monkeypatch.setattr(
            client_mod, "mint_child_token",
            lambda **kw: {"token": "t", "token_id": "i",
                          "expires_at": 0, "budget_usd": 1,
                          "request_budget": 1000},
        )
        creds = agent._setup_cc_proxy_credentials("1.00", 60, "x")
        env = agent._guest_env(creds, skill=False)
        assert env["ANTHROPIC_BEDROCK_MANTLE_BASE_URL"] == agent._ORIGIN + "/bedrock/mantle"
        assert env["ANTHROPIC_BEDROCK_BASE_URL"] == agent._ORIGIN + "/bedrock"
        assert env["CLAUDE_CODE_SKIP_MANTLE_AUTH"] == "1"

    @pytest.mark.parametrize("budget", ["not-a-number", "NaN", "inf", "0", "-1"])
    def test_bad_budget_fails_fast(self, monkeypatch, budget):
        monkeypatch.setenv("RAPTOR_LLM_SOCKET", "/tmp/llm.sock")
        with pytest.raises(RuntimeError, match="budget"):
            agent._setup_cc_proxy_credentials(budget, 60, "x")

    def test_missing_child_plane_socket_fails_fast(
        self, monkeypatch, tmp_path,
    ):
        """No child-plane socket next to the worker socket → refuse.
        Falling back to bridging the worker socket would silently hand
        the sandbox the admin plane (renewal + /_child/*)."""
        worker = tmp_path / "llm.sock"
        worker.touch()
        monkeypatch.setenv("RAPTOR_LLM_SOCKET", str(worker))
        with pytest.raises(RuntimeError, match="child-plane"):
            agent._setup_cc_proxy_credentials("5.00", 900, "test")


class TestSettlement:

    def _creds(self):
        return agent._CCProxyCredentials(
            token="tok", token_id="tid", child_socket=Path("/unused"), budget_usd=5.0,
        )

    def test_observed_unpriced_usage_marks_even_a_partially_priced_skill(self, monkeypatch, tmp_path):
        import core.llm.dispatcher.client as client_mod

        monkeypatch.setattr(client_mod, "revoke_child_token", lambda _: {"revoked": True})
        monkeypatch.setattr(client_mod, "child_token_spend", lambda *args, **kwargs: {
            "status": "revoked", "spent_usd": 0.75, "requests_in_flight": 0,
            "requests_made": 2, "unpriced_requests": 1, "unscanned_requests": 0,
        })
        ledger = agent._settle_cc_proxy_credentials(self._creds(), tmp_path, "test")
        artifact = json.loads((tmp_path / "cc-proxy-spend.json").read_text())
        assert ledger.settlement == artifact["settlement"] == "unpriced"
        assert artifact["cost_is_lower_bound"] is True
        assert artifact["unpriced_requests"] == 1 and artifact["reconciled_usd"] == 0.75

    @pytest.mark.parametrize("change", [
        {"unscanned_requests": 1}, {"unpriced_requests": -1}, {"requests_in_flight": False},
        {"spent_usd": None}, {"spent_usd": "missing"}, {"spent_usd": 10**400},
        {"unscanned_requests": None},
    ])
    def test_incomplete_or_invalid_snapshot_never_certifies_spend(self, monkeypatch, change):
        import core.llm.dispatcher.client as client_mod

        monkeypatch.setattr(client_mod, "revoke_child_token", lambda _: {"revoked": True})
        monkeypatch.setattr(client_mod, "child_token_spend", lambda *args, **kwargs: {
            "status": "revoked", "spent_usd": 0, "requests_in_flight": 0,
            "unpriced_requests": 0, "unscanned_requests": 0, **change,
        })
        ledger = agent._settle_cc_proxy_credentials(self._creds(), None, "test")
        assert ledger.settlement == "unavailable"

    def test_settle_reconciles_revokes_and_writes_artifact(
        self, monkeypatch, tmp_path,
    ):
        calls = {"revoked": []}
        import core.llm.dispatcher.client as client_mod
        monkeypatch.setattr(
            client_mod, "child_token_spend",
            lambda tid, **kw: {
                "token_id": tid, "spent_usd": 0.75, "budget_usd": 5.0,
                "requests_made": 3, "unpriced_requests": 0, "unscanned_requests": 0,
                "last_model": "claude-opus-4-8", "status": "revoked",
                "requests_in_flight": 0,
            },
        )
        monkeypatch.setattr(
            client_mod, "revoke_child_token",
            lambda tid, **kw: calls["revoked"].append(tid) or {
                "revoked": True,
            },
        )
        agent._settle_cc_proxy_credentials(self._creds(), tmp_path, "test")
        assert calls["revoked"] == ["tid"]
        artifact = json.loads(
            (tmp_path / "cc-proxy-spend.json").read_text(),
        )
        assert artifact["dispatcher_spent_usd"] == 0.75
        assert artifact["settlement"] == "settled"
        # Max-of-ledgers with a 0 child report → dispatcher ledger.
        assert artifact["reconciled_usd"] == 0.75
        assert artifact["token_id"] == "tid"
        assert artifact["budget_usd"] == 5.0

    def test_settle_survives_dispatcher_gone(self, monkeypatch, tmp_path):
        """Best-effort: a dispatcher that died mid-run must not turn
        settlement into a crash (the dispatch outcome already stands)."""
        import core.llm.dispatcher.client as client_mod

        def _raise(*a, **kw):
            raise RuntimeError("LLM dispatcher unreachable")

        monkeypatch.setattr(client_mod, "child_token_spend", _raise)
        monkeypatch.setattr(client_mod, "revoke_child_token", _raise)
        agent._settle_cc_proxy_credentials(self._creds(), tmp_path, "test")
        artifact = json.loads(
            (tmp_path / "cc-proxy-spend.json").read_text(),
        )
        assert artifact["dispatcher_spent_usd"] == 0.0
        assert artifact["settlement"] == "unavailable"


class TestRunSkillDispatchProxyMode:

    def test_proxy_setup_failure_fails_pass_no_env_fallback(
        self, monkeypatch, tmp_path,
    ):
        """Knob on + no dispatcher route → the pass FAILS with a clear
        reason; the CC child is never spawned with env credentials."""
        monkeypatch.setenv(agent._CC_CREDENTIAL_MODE_ENV, "proxy")
        monkeypatch.delenv("RAPTOR_LLM_SOCKET", raising=False)

        # Pass the gate chain without touching real infrastructure.
        import core.security.rule_of_two as rot
        monkeypatch.setattr(
            rot, "require_human_or_sandbox_for_agentic_pass",
            lambda _cmd: None,
        )
        monkeypatch.setattr("core.sandbox.check_agent_vm_available", lambda: True)
        run_dir = tmp_path / "run"
        run_dir.mkdir()
        monkeypatch.setattr(
            sd, "start_lifecycle",
            lambda _c, _t, parent_run_dir=None: sd.LifecycleStart(run_dir))
        failures: list = []
        monkeypatch.setattr(
            sd, "fail_lifecycle",
            lambda rd, msg: failures.append((rd, msg)),
        )
        spawned: list = []
        monkeypatch.setattr(
            "core.sandbox.run_agent_vm",
            lambda *a, **kw: spawned.append(kw),
        )

        result = sd.run_skill_dispatch(
            command="understand",
            target=tmp_path,
            tools="Read",
            budget_usd="5.00",
            timeout_s=60,
            caller_label="test",
            log_label="test-pass",
            build_prompt=lambda _rd: "prompt",
        )
        assert result.ran is False
        assert "credential-proxy setup failed" in result.skipped_reason
        assert "RAPTOR_LLM_SOCKET" in result.skipped_reason
        assert spawned == []          # never dispatched
        assert failures and "credential-proxy setup" in failures[0][1]
