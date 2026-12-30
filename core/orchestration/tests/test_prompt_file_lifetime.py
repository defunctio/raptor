"""Prompt handling and credential lifetime across VM handoff and interruption."""

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.llm import cc_adapter, cc_agent
from core.orchestration import skill_dispatch as sd
from core.sandbox import SandboxSetupError
from core.sandbox.agent_vm import protocol as wire

pytestmark = pytest.mark.usefixtures("cc_spawn_machinery_enabled")


@pytest.fixture
def dispatch(monkeypatch, tmp_path):
    monkeypatch.delenv("RAPTOR_NO_CLAUDE", raising=False)
    monkeypatch.setenv("RAPTOR_CC_CREDENTIAL_MODE", "proxy")
    monkeypatch.setattr("core.sandbox.check_agent_vm_available", lambda: True)
    for key in ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY"):
        monkeypatch.delenv(key, raising=False)
    creds = cc_agent._CCProxyCredentials("scoped", "id", Path("/unused/llm-child.sock"), 1.0)
    mint = Mock(return_value=creds)
    settle = Mock()
    monkeypatch.setattr(cc_agent, "_setup_cc_proxy_credentials", mint)
    monkeypatch.setattr(cc_agent, "_settle_cc_proxy_credentials", settle)
    monkeypatch.setattr(cc_adapter, "system_prompt_file_for", Mock(side_effect=AssertionError))
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    target = tmp_path / "src"
    target.mkdir()
    failures, completed = [], []
    monkeypatch.setattr(sd, "start_lifecycle", lambda *_, **__: sd.LifecycleStart(run_dir))
    monkeypatch.setattr(sd, "fail_lifecycle", lambda rd, reason: failures.append(reason))
    monkeypatch.setattr(sd, "_complete_lifecycle", lambda rd: completed.append(rd))
    run = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
    monkeypatch.setattr("core.sandbox.run_agent_vm", run)
    return SimpleNamespace(
        invoke=lambda: sd.run_skill_dispatch(
            command="understand", target=target, tools="Read", budget_usd="1",
            timeout_s=60, caller_label="test", log_label="test",
            build_prompt=lambda _: "operator context café",
        ),
        failures=failures, completed=completed, settle=settle, run=run, mint=mint,
        creds=creds, target=target, output=run_dir,
    )


@pytest.mark.parametrize("mode", ["proxy", "env"])
def test_no_host_prompt_file_in_either_mode(dispatch, monkeypatch, mode):
    monkeypatch.setenv("RAPTOR_CC_CREDENTIAL_MODE", mode)
    assert dispatch.invoke().ran
    args, kwargs = dispatch.run.call_args
    assert kwargs["prompt"] == "operator context café"
    assert kwargs["prompt"] not in args[0] and "stdin" not in kwargs
    assert kwargs["output"] == dispatch.output
    assert dispatch.completed == [dispatch.output] and not dispatch.failures
    if mode == "proxy":
        dispatch.settle.assert_called_once_with(dispatch.creds, dispatch.output, "test")
    else:
        dispatch.mint.assert_not_called()
        dispatch.settle.assert_not_called()


def test_proxy_credentials_and_system_prompt_stay_off_host_argv(dispatch, monkeypatch):
    for key in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_CUSTOM_HEADERS",
                "AWS_SECRET_ACCESS_KEY", "RAPTOR_SESSION_TOKEN", "ANTHROPIC_AUTH_TOKEN",
                "CLAUDE_CODE_NEW_SETTING", "RAPTOR_CC_VM_DIR", "RAPTOR_LLM_SOCKET"):
        monkeypatch.setenv(key, "host-only")
    cfg = cc_adapter.CCDispatchConfig(claude_bin=wire.AGENT, system_prompt="private system")
    cc_agent.run_cc_agent(
        cfg, target=dispatch.target, prompt="private user", caller_label="test", recheck=lambda: False,
    )
    args, kwargs = dispatch.run.call_args
    cmd, = args
    assert cmd[0] == wire.AGENT
    assert cmd[cmd.index("--system-prompt-file") + 1] == wire.PROMPT
    assert cmd[cmd.index("--allowed-tools") + 1] == cmd[cmd.index("--tools") + 1] == cfg.tools
    assert "--strict-mcp-config" in cmd and "--no-session-persistence" in cmd
    assert not any(word in " ".join(cmd) for word in ("private", "host-only", dispatch.creds.token))
    assert kwargs["prompt"] == "private user" and kwargs["system_prompt"] == cfg.system_prompt
    assert kwargs["dispatcher"] == dispatch.creds.child_socket
    env = kwargs["env"]
    assert "host-only" not in env.values()
    assert env["ANTHROPIC_AUTH_TOKEN"] == dispatch.creds.token
    assert env["ANTHROPIC_BASE_URL"] == cc_agent._ORIGIN + "/anthropic"
    assert "HTTPS_PROXY" not in env
    dispatch.settle.assert_called_once_with(dispatch.creds, None, "test")


def test_env_passes_only_selected_provider_settings(dispatch, monkeypatch):
    monkeypatch.setenv("RAPTOR_CC_CREDENTIAL_MODE", "env")
    monkeypatch.setattr(cc_adapter, "cc_subprocess_env", lambda **kwargs: {
        "ANTHROPIC_API_KEY": "fixture", "ANTHROPIC_MODEL": "model",
        "HTTPS_PROXY": "host-only", "NO_PROXY": "*", "AWS_PROFILE": "host-only",
        "RAPTOR_SESSION_TOKEN": "host-only", "PATH": "host-only", "HOME": "host-only",
        "LD_PRELOAD": "host-only", "CLAUDE_CONFIG_DIR": "host-only",
    })
    assert dispatch.invoke().ran
    env = dispatch.run.call_args.kwargs["env"]
    assert "host-only" not in env.values() and "NO_PROXY" not in env
    assert env["ANTHROPIC_API_KEY"] == "fixture" and env["ANTHROPIC_MODEL"] == "model"
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        assert env[key] == cc_agent._ORIGIN


@pytest.mark.parametrize(("backend", "expected"), [
    ("", cc_agent._ANTHROPIC_AUTH),
    ("BEDROCK", cc_agent._BEDROCK_AUTH),
    ("VERTEX", set()),
    ("FOUNDRY", set()),
])
def test_env_restricts_credentials_to_the_selected_provider(monkeypatch, backend, expected):
    names = cc_agent._ANTHROPIC_AUTH | cc_agent._BEDROCK_AUTH
    source = dict.fromkeys(names, "synthetic")
    if backend:
        source[f"CLAUDE_CODE_USE_{backend}"] = "1"
    monkeypatch.setattr(cc_adapter, "cc_subprocess_env", lambda **kwargs: source)
    env = cc_agent._guest_env(None, skill=False)
    assert env.keys() & names == expected


@pytest.mark.parametrize("error", [
    OSError("failed"), SandboxSetupError("boot failed"), subprocess.TimeoutExpired([], 1),
    RuntimeError("unexpected"), KeyboardInterrupt(), SystemExit(1),
])
def test_settles_and_fails_lifecycle_on_dispatch_failure(dispatch, error):
    dispatch.run.side_effect = error
    if isinstance(error, (RuntimeError, KeyboardInterrupt, SystemExit)):
        with pytest.raises(type(error)):
            dispatch.invoke()
    else:
        assert not dispatch.invoke().ran
    dispatch.settle.assert_called_once_with(dispatch.creds, dispatch.output, "test")
    assert len(dispatch.failures) == 1 and not dispatch.completed


def test_does_not_log_sensitive_setup_failure(dispatch, monkeypatch, caplog):
    def fail(**kwargs):
        raise RuntimeError("host-only")

    monkeypatch.setattr(cc_adapter, "cc_subprocess_env", fail)
    result = dispatch.invoke()
    assert not result.ran and "credential-proxy" in result.skipped_reason
    assert "host-only" not in caplog.text + result.skipped_reason
    dispatch.run.assert_not_called()
    dispatch.settle.assert_called_once()


def test_interrupted_spend_read_still_revokes(monkeypatch):
    from core.llm.dispatcher import client

    revoke = Mock()
    monkeypatch.setattr(client, "child_token_spend", Mock(side_effect=KeyboardInterrupt))
    monkeypatch.setattr(client, "revoke_child_token", revoke)
    creds = cc_agent._CCProxyCredentials("scoped", "id", Path("/unused"), 1.0)
    with pytest.raises(KeyboardInterrupt):
        cc_agent._settle_cc_proxy_credentials(creds, None, "test")
    revoke.assert_called_once_with("id")


@pytest.mark.parametrize("binary,strict", [("/usr/bin/claude", True), (wire.AGENT, False)])
def test_rejected_configuration_never_mints_or_launches(dispatch, binary, strict):
    cfg = cc_adapter.CCDispatchConfig(claude_bin=binary, strict_mcp=strict)
    with pytest.raises(SandboxSetupError):
        cc_agent.run_cc_agent(
            cfg, target=dispatch.target, prompt="", caller_label="test", recheck=lambda: False,
        )
    dispatch.mint.assert_not_called()
    dispatch.run.assert_not_called()
