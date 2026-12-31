"""Private local dispatcher, generated child grants and no provider requests."""

from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from core.config import RaptorConfig
from core.llm import cc_agent as agent
from core.llm.dispatcher import client, spawn
from core.llm.dispatcher.auth import CredentialStore
from core.llm.dispatcher.server import LLMDispatcher
from core.sandbox import SandboxSetupError
from core.sandbox.agent_vm import capacity, credentials, runner
from core.sandbox.tests.test_agent_vm_native import guest as guest
from core.sandbox.tests.test_agent_vm_native import probe_settings
from vm.agent import doctor


@contextmanager
def _operator(root):
    settings = {
        **capacity.operator_env(),
        "HOME": str(root), "PATH": os.defpath, "XDG_DATA_HOME": str(root / "data"),
        "RAPTOR_CC_CREDENTIAL_MODE": "env", credentials.POLICY: "dispatcher-only",
        "RAPTOR_CC_MODEL": "vm-policy-probe", "_RAPTOR_TRUSTED": "1",
    }
    store = CredentialStore.__new__(CredentialStore)
    store._keys = {}
    with patch.dict(os.environ, settings, clear=True):
        dispatcher = LLMDispatcher(
            run_id="vm-policy", creds=store, audit_path=root / "audit.jsonl",
            token_ttl_s=3600, token_budget=100,
        )
        try:
            route, fd = dispatcher.allocate_worker(label="guest-fixture")
            os.environ["RAPTOR_LLM_SOCKET"] = route
            for marker in (
                "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
                "ANTHROPIC_CUSTOM_HEADERS", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
                "AWS_SESSION_TOKEN", "AWS_BEARER_TOKEN_BEDROCK", "ANTHROPIC_BASE_URL",
                "ANTHROPIC_BEDROCK_BASE_URL", "ANTHROPIC_BEDROCK_MANTLE_BASE_URL", "RAPTOR_CI",
            ):
                os.environ[marker] = "private-fixture"
            with patch.object(client, "_cached_token", client.read_token(fd)):
                yield dispatcher
        finally:
            dispatcher.shutdown()


def test_direct_probe_environments_retain_only_the_operator_limit(tmp_path, monkeypatch):
    monkeypatch.setenv(capacity.MAX_GUESTS, "1")
    monkeypatch.setenv("AWS_PROFILE", "ignored")
    settings = probe_settings(tmp_path)
    assert settings[capacity.MAX_GUESTS] == "1" and "AWS_PROFILE" not in settings
    with _operator(tmp_path):
        assert os.environ[capacity.MAX_GUESTS] == "1" and "AWS_PROFILE" not in os.environ


def _call(root):
    config = agent.CCDispatchConfig(claude_bin=agent.GUEST_AGENT, timeout_s=120)
    return agent.run_cc_agent(
        config, target=root, prompt="offline", caller_label="fixture", recheck=lambda: False,
    )


@pytest.mark.parametrize("bedrock", [True, False])
def test_mandatory_local_mint_and_cleanup(tmp_path, bedrock):
    recorded = []

    def capture(cmd, **kwargs):
        route, env = kwargs["dispatcher"], kwargs["env"]
        assert route == dispatcher.child_socket_path and not kwargs["proxy_hosts"]
        assert env["ANTHROPIC_MODEL"] == "vm-policy-probe"
        assert len(env["ANTHROPIC_AUTH_TOKEN"]) == 43
        assert not any("private-fixture" in value for value in env.values())
        assert not any(name.startswith("AWS_") for name in env)
        assert credentials.checked_environment(route, env, []) == env
        with pytest.raises(SandboxSetupError):
            credentials.checked_environment(route, {**env, "extra": "value"}, [])
        with pytest.raises(SandboxSetupError):
            credentials.checked_environment(route, env, ["example.invalid"])
        if bedrock:
            assert env["ANTHROPIC_BEDROCK_MANTLE_BASE_URL"] == agent._ORIGIN + "/bedrock/mantle"
            assert "ANTHROPIC_BASE_URL" not in env
        else:
            assert env["ANTHROPIC_BASE_URL"] == agent._ORIGIN + "/anthropic"
        recorded.append(True)

    with _operator(tmp_path) as dispatcher, patch("core.sandbox.run_agent_vm", capture):
        if bedrock:
            os.environ["CLAUDE_CODE_USE_BEDROCK"] = "1"
        assert agent._cc_credential_mode() == "proxy"
        report = doctor.diagnose()
        assert report["credential_policy"] == "dispatcher-only" and report["credential_route"] == "proxy"
        assert "private-fixture" not in json.dumps(report)
        _call(tmp_path)
        with pytest.raises(SandboxSetupError):
            credentials.checked_environment(dispatcher.child_socket_path, {}, [])
    assert recorded == [True]
    events = [json.loads(row)["event"] for row in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert events.count("child_token.issue") == events.count("child_token.revoke") == 1


@pytest.mark.parametrize("fault", [
    "unset-route", "missing-child", "missing-worker", "missing-model", "wildcard", "missing-worker-token",
    "malformed", "missing-token", "missing-scope", "different-scope", "expired", "over-budget",
    "session-default", "invalid-aux",
])
def test_missing_route_or_scope_never_falls_back(tmp_path, fault):
    with (
        _operator(tmp_path), patch("core.sandbox.run_agent_vm") as launch,
        patch.object(agent, "_guest_env", side_effect=AssertionError),
        patch.object(client, "revoke_child_token") as revoke,
        patch.object(client, "mint_child_token") as mint,
    ):
        receipt = dict(
            token="T" * 43, token_id="a" * 16, budget_usd=1.0, request_budget=10,
            expires_at=time.time() + 300, models=["vm-policy-probe"],
        )
        mint.return_value = receipt
        if fault == "unset-route":
            del os.environ["RAPTOR_LLM_SOCKET"]
        elif fault == "missing-child":
            os.environ["RAPTOR_LLM_SOCKET"] = str(tmp_path / "llm.sock")
        elif fault == "missing-worker":
            os.environ["RAPTOR_LLM_SOCKET"] = str(tmp_path / "other.sock")
        elif fault == "missing-model":
            del os.environ["RAPTOR_CC_MODEL"]
            assert doctor.diagnose()["checks"]["credentials"] == "unverified"
        elif fault == "wildcard":
            os.environ["RAPTOR_CC_MODEL"] = "*"
            assert doctor.diagnose()["checks"]["credentials"] == "blocked"
        elif fault == "session-default":
            os.environ["RAPTOR_CC_MODEL"] = "session-default"
            with patch.dict(os.environ, {"ANTHROPIC_MODEL": "local-model"}):
                assert doctor.diagnose()["checks"]["credentials"] == "passed"
            assert doctor.diagnose()["checks"]["credentials"] == "unverified"
        elif fault == "invalid-aux":
            os.environ["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = "*"
            assert doctor.diagnose()["checks"]["credentials"] == "blocked"
        elif fault == "missing-worker-token":
            mint.side_effect = RuntimeError("private-fixture")
        elif fault == "malformed":
            mint.return_value = None
        elif fault == "missing-token":
            del receipt["token"]
        elif fault == "missing-scope":
            del receipt["models"]
        elif fault == "different-scope":
            receipt["models"] = ["other"]
        elif fault == "expired":
            receipt["expires_at"] = time.time() - 1
        elif fault == "over-budget":
            receipt["budget_usd"] = 9.0
        with pytest.raises(SandboxSetupError) as error:
            _call(tmp_path)
        assert "private-fixture" not in str(error.value)
        launch.assert_not_called()
        if fault in {"missing-model", "session-default", "wildcard", "invalid-aux"}:
            mint.assert_not_called()
        if fault in {"missing-token", "missing-scope", "different-scope", "expired", "over-budget"}:
            revoke.assert_called_once_with(receipt["token_id"])


@pytest.mark.parametrize("policy", ["", "off", "dispatcher-only"])
def test_reduced_worker_env_and_direct_backend_respect_policy(tmp_path, monkeypatch, policy):
    monkeypatch.setenv(credentials.POLICY, policy)
    assert RaptorConfig.llm_routing_env()[credentials.POLICY] == policy
    popen = Mock()
    monkeypatch.setattr(spawn, "subprocess", SimpleNamespace(Popen=popen))
    dispatcher = SimpleNamespace(allocate_worker=lambda **kw: ("unused", os.open(os.devnull, os.O_RDONLY)))
    spawn.spawn_worker(dispatcher, ["unused"], label="fixture", env={credentials.POLICY: "allow-standalone"})
    assert popen.call_args.kwargs["env"][credentials.POLICY] == policy
    with patch.object(runner, "_runtime", side_effect=AssertionError), pytest.raises(SandboxSetupError):
        runner.run_agent_vm(
            [agent.GUEST_AGENT], target=tmp_path, env={}, prompt="offline", timeout=1,
            proxy_hosts=["example.invalid"], caller_label="fixture",
        )


def test_compatible_installation_can_explicitly_use_standalone(monkeypatch):
    monkeypatch.setenv(credentials.POLICY, "allow-standalone")
    monkeypatch.setenv("RAPTOR_CC_CREDENTIAL_MODE", "env")
    assert agent._cc_credential_mode() == "env"
    assert doctor.diagnose()["credential_route"] == "standalone"


@pytest.mark.integration
@pytest.mark.fresh_process
@pytest.mark.usefixtures("guest")
@pytest.mark.parametrize("route", ["skill", "review", "build"])
def test_policy_guest_dispatch(tmp_path, route):
    from core.build.build_detector import BuildDetector
    from core.orchestration import skill_dispatch as skill
    from packages.llm_analysis.cc_dispatch import invoke_cc_simple

    source, output = tmp_path / "target", tmp_path / "reports"
    output.mkdir()
    with _operator(tmp_path):
        if route == "skill":
            with (
                patch.object(skill, "start_lifecycle", return_value=skill.LifecycleStart(output)),
                patch.object(skill, "_complete_lifecycle") as complete, patch.object(skill, "fail_lifecycle") as fail,
            ):
                outcome = skill.run_skill_dispatch(
                    command="test", target=source, tools="Read", budget_usd="1.00",
                    timeout_s=210, caller_label="vm-probe", log_label="vm-probe",
                    build_prompt=lambda _: "offline skill",
                )
                assert outcome.ran
                complete.assert_called_once()
                fail.assert_not_called()
            assert (output / "report.md").read_text() == "skill probe"
        elif route == "review":
            reply = invoke_cc_simple("offline review", None, source, "unused", output,
                                     timeout=210, system_prompt="probe role")
            assert reply.result.get("content") == "review probe" and reply.cost == 0
        else:
            result = BuildDetector(source)._cc_suggest_flags(
                [{"file": "source.txt", "error": "synthetic"}], "cpp",
            )
            assert result == {"includes": [], "defines": ["-DVM_PROBE"]}
    events = [json.loads(row)["event"] for row in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert events.count("child_token.issue") == events.count("child_token.revoke") == 1
