"""Admission and evidence checks without Docker, QEMU, provider access or host secrets."""

import json
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import Mock

import pytest

from core.sandbox.agent_vm import capacity
from core.testing.module_bindings import patch_module_attribute
from vm.agent import acceptance

COMMIT = "a" * 40


def _report(tmp_path, accelerator="kvm", change=None):
    root = ET.Element("testsuite")
    for name in acceptance.CASES:
        case = ET.SubElement(root, "testcase", name=name)
        fields = ET.SubElement(case, "properties")
        for key, value in (("vm_accelerator", accelerator), ("vm_launches", "1"), ("vm_survivors", "0")):
            ET.SubElement(fields, "property", name=key, value=value)
        ET.SubElement(case, "system-out").text = "unpublished test data"
    if change:
        change(root)
    report = tmp_path / "report.xml"
    ET.ElementTree(root).write(report)
    return report


@pytest.mark.parametrize("accelerator", ["kvm", "hvf", "tcg"])
def test_evidence_requires_all_nine_boots_and_clean_groups(tmp_path, accelerator):
    report = _report(tmp_path, accelerator)
    result = acceptance._summarize(report, accelerator, 0)
    assert result["status"] == "passed"
    assert result["accelerator"] == accelerator
    assert result["confirmed_boots"] == 9 and result["surviving_guest_groups"] == 0
    assert {"skill", "review", "build_advice", "interruption"} <= result["checks"].keys()
    assert "unpublished" not in json.dumps(result)
    assert acceptance._summarize(report, accelerator, 1)["status"] == "failed"


@pytest.mark.parametrize("problem", ["skipped", "missing", "error", "failure", "survivor", "no-boot", "unknown"])
def test_never_certify_a_partial_run_or_expose_raw_errors(tmp_path, problem):
    def change(root):
        case = root[0]
        if problem == "missing":
            root.remove(case)
        elif problem in ("skipped", "error", "failure"):
            ET.SubElement(case, problem).text = "private details"
        else:
            name, value = {
                "survivor": ("vm_survivors", "1"), "no-boot": ("vm_launches", "0"),
                "unknown": ("vm_accelerator", "private details"),
            }[problem]
            case.find(f"./properties/property[@name='{name}']").set("value", value)

    result = acceptance._summarize(_report(tmp_path, change=change), "kvm", 0)
    assert result["status"] == "failed"
    assert "private" not in json.dumps(result)
    if problem == "survivor":
        assert result["surviving_guest_groups"] == 1
    if problem in ("missing", "no-boot"):
        assert result["surviving_guest_groups"] is None


def test_tcg_never_certifies_native_or_unknown_cases(tmp_path):
    report = _report(tmp_path, "tcg")
    result = acceptance._summarize(report, "hvf", 0)
    assert result["accelerator"] == "tcg" and result["status"] == "failed"
    for name in (next(iter(acceptance.CASES)), "private details"):
        report = _report(tmp_path, change=lambda root: ET.SubElement(root, "testcase", name=name))
        with pytest.raises(ValueError, match="unexpected or repeated case"):
            acceptance._summarize(report, "kvm", 0)


@pytest.mark.parametrize("issue", ["event", "actions", "short", "different", "dirty", "override"])
def test_trust_gate_precedes_build_and_launch(monkeypatch, issue):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    if issue == "event":
        monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request_target")
    if issue == "actions":
        monkeypatch.setenv("GITHUB_ACTIONS", "true")

    def git(cmd, *args):
        if cmd == "rev-parse":
            return "b" * 40 if issue == "different" else COMMIT
        return " M private" if issue == "dirty" else ""

    monkeypatch.setattr(acceptance, "_git", git)
    monkeypatch.setattr(acceptance, "_hypervisor", lambda *_: pytest.fail("should refuse"))
    result = acceptance.run(COMMIT[:7] if issue == "short" else COMMIT, emulated=False,
                            qemu=Path("override") if issue == "override" else None)
    assert result["status"] == "refused" and result["revision"] is None


@pytest.mark.parametrize(("system", "arch", "expected"), [
    ("linux", "x86_64", "kvm"), ("darwin", "arm64", "hvf"),
])
def test_missing_accelerator_is_unavailable_and_has_no_cleanup_claim(monkeypatch, system, arch, expected):
    monkeypatch.setattr(acceptance, "_trusted", lambda _: True)
    monkeypatch.setattr(acceptance.sys, "platform", system)
    patch_module_attribute(monkeypatch, acceptance, "platform", "machine", lambda: arch)
    monkeypatch.setattr(acceptance, "_hypervisor", lambda *_: None)
    monkeypatch.setattr(acceptance.sys, "path", list(acceptance.sys.path))
    result = acceptance.run(COMMIT, emulated=False)
    assert result["revision"] == COMMIT and result["status"] == "unavailable"
    assert result["requested_accelerator"] == expected and result["accelerator"] is None
    assert result["confirmed_boots"] == 0 and result["surviving_guest_groups"] is None


@pytest.mark.parametrize("cap", [None, "1"])
def test_clean_acceptance_environment_keeps_only_capacity_setting(tmp_path, monkeypatch, cap):
    monkeypatch.delenv(capacity.MAX_GUESTS, raising=False)
    if cap is not None:
        monkeypatch.setenv(capacity.MAX_GUESTS, cap)
    monkeypatch.setenv("RAPTOR_CC_MODEL", "ignored")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ignored")
    run = Mock()
    patch_module_attribute(monkeypatch, acceptance, "subprocess", "run", run)
    monkeypatch.setattr(acceptance, "_summarize", lambda *_: {})
    acceptance._exercise(tmp_path, Path("tool"), "tcg", "x86_64")
    env = run.call_args.kwargs["env"]
    assert env.get(capacity.MAX_GUESTS) == cap
    assert "RAPTOR_CC_MODEL" not in env and "ANTHROPIC_API_KEY" not in env


@pytest.mark.parametrize("cap", ["", "0", "257"])
def test_invalid_guest_limit_refused_before_build(monkeypatch, cap):
    monkeypatch.setenv(capacity.MAX_GUESTS, cap)
    monkeypatch.setattr(acceptance.sys, "path", list(acceptance.sys.path))
    monkeypatch.setattr(acceptance, "_trusted", lambda _: True)
    monkeypatch.setattr(acceptance, "_hypervisor", lambda *_: pytest.fail("invalid guest limit"))
    result = acceptance.run(COMMIT, emulated=True)
    assert result["status"] == "refused" and result["reason"] == "invalid_guest_limit"
