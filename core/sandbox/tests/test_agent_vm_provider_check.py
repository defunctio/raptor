"""The provider acceptance worksheet never needs an account, a guest or a network."""

import io
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from vm.agent import provider_check as form


def test_proxy_checklist_requires_an_authenticated_worker(monkeypatch):
    from core.llm.dispatcher import spawn, spawn_worker

    guide = Path(__file__).resolve().parents[3] / "docs/agent-vm-provider-check.md"
    proxy = guide.read_text().split("**Proxy**", 1)[1].split("**Standalone**", 1)[0]
    assert "core.llm.dispatcher.spawn_worker" in proxy
    assert "authenticated worker" in proxy and "RAPTOR_LLM_SOCKET" in proxy

    # Exercise the documented launcher with an inert descriptor and no child.
    def launch(cmd, *, env, pass_fds):
        assert env["RAPTOR_LLM_SOCKET"] == "worker.sock"
        assert env["RAPTOR_CC_CREDENTIAL_MODE"] == "proxy"
        assert pass_fds == (int(env["RAPTOR_LLM_TOKEN_FD"]),)
        return SimpleNamespace(wait=lambda: 0)

    monkeypatch.setenv("RAPTOR_CC_CREDENTIAL_MODE", "proxy")
    monkeypatch.setattr(spawn, "subprocess", SimpleNamespace(Popen=launch))
    with open(os.devnull, "rb") as inert:
        dispatcher = SimpleNamespace(allocate_worker=lambda **kw: ("worker.sock", os.dup(inert.fileno())))
        assert spawn_worker(dispatcher, ["fixture"], label="worksheet").wait() == 0


def _run(monkeypatch, capsys, raw):
    monkeypatch.setattr(form.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw)))
    rc = form.main(["--summarize"])
    out, err = capsys.readouterr()
    assert "private" not in out + err
    return rc, json.loads(out) if out else None


def _completed(mode="proxy"):
    data = form.template(mode)
    data.update(
        revision="a" * 40, cli_version="2.1.0", provider="anthropic",
        approved_account=True, approved_budget=True, synthetic_only=True, production_guest=True,
        checks=dict.fromkeys(form.CHECKS, "passed"),
    )
    return data


@pytest.mark.parametrize("mode", form.MODES)
def test_empty_worksheet_is_unverified_and_distinct_from_manual_results(mode, monkeypatch, capsys):
    assert form.main(["--template", mode]) == 0
    rc, result = _run(monkeypatch, capsys, capsys.readouterr().out.encode())
    assert rc == 3 and result["status"] == "unverified"
    assert result["mode"] == mode and result["cli_version"] is None
    assert set(result["checks"].values()) == {"unverified"}
    complete = _completed(mode)
    rc, result = _run(monkeypatch, capsys, json.dumps(complete).encode())
    assert rc == 0 and result["status"] == "passed"
    assert result["mode"] == mode and result["evidence"] == "operator_report"
    assert result["revision"] == complete["revision"] and result["cli_version"] == "2.1.0"
    assert result["checks"] == complete["checks"]


@pytest.mark.parametrize("check", form.CHECKS)
def test_every_requirement_is_mandatory(check):
    data = _completed()
    for outcome in ("failed", "unverified"):
        data["checks"][check] = outcome
        assert form.summarize(json.dumps(data).encode())["status"] == outcome


@pytest.mark.parametrize("change", [
    {"note": "private"}, {"mode": "private"}, {"approved_account": False},
    {"approved_budget": False}, {"approved_budget": 1}, {"synthetic_only": False},
    {"production_guest": False}, {"revision": "a" * 7}, {"revision": None},
    {"cli_version": "2.0.0-private"}, {"provider": "private"}, {"provider": None},
    {"checks": {}}, {"checks": dict.fromkeys(form.CHECKS, "private")},
])
def test_invalid_or_excess_data_is_rejected_without_echo(change, monkeypatch, capsys):
    data = {**_completed(), **change}
    assert _run(monkeypatch, capsys, json.dumps(data).encode()) == (2, None)


def test_report_rejects_duplicate_keys_or_malformed_input(monkeypatch, capsys):
    valid = json.dumps(_completed()).encode()
    for raw in (b'{"mode":"private",' + valid[1:], b"private" * 700, b"\xff", b"[", b"[]"):
        assert _run(monkeypatch, capsys, raw) == (2, None)


def test_failure_takes_precedence_over_incomplete_evidence(monkeypatch, capsys):
    data = _completed("standalone")
    data["checks"].update(teardown="failed", usage="unverified")
    rc, result = _run(monkeypatch, capsys, json.dumps(data).encode())
    assert rc == 1 and result["status"] == "failed"
