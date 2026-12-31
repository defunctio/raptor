"""Inspect the local production VM configuration and optionally verify a boot."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.config import agent_vm_trust
from core.config.agent_vm import AgentVM, requested_backend, requested_placement
from core.llm import cc_agent
from core.llm.cc_adapter import cc_transport_disabled
from core.llm.litellm_migration import migration_required
from core.sandbox.agent_vm import capacity, credentials, protocol, runner
from core.sandbox.errors import SandboxSetupError
from core.security.credential_env import ANTHROPIC_FIRST_PARTY_AUTH_VARS

EXIT = {"static_checks_passed": 0, "boot_verified": 0, "boot_failed": 1, "blocked": 2, "unverified": 3}
ERRORS = (OSError, ValueError, RuntimeError, subprocess.SubprocessError, SandboxSetupError)


def _credential_route() -> tuple[str, str]:
    """Inspect policy and presence only. Never acquire or test a credential."""
    try:
        mode = cc_agent._cc_credential_mode()
    except SandboxSetupError:
        return "unknown", "blocked"
    bedrock = bool(os.environ.get("CLAUDE_CODE_USE_BEDROCK"))
    alternate = os.environ.get("CLAUDE_CODE_USE_VERTEX") or os.environ.get("CLAUDE_CODE_USE_FOUNDRY")
    if mode == "proxy":
        try:
            if alternate and not bedrock:
                return "proxy", "blocked"
            child = cc_agent._cc_child_socket()
            runner.check_child_socket(child)
            worker = child.with_name("llm.sock")
            if (worker.is_symlink() or not worker.is_socket() or worker.stat().st_uid != os.geteuid()
                    or worker.stat().st_nlink != 1):
                return "proxy", "blocked"
            if credentials.required():
                # Skip the unrelated effort factory, which logs invalid input.
                config = cc_agent.CCDispatchConfig(claude_bin=cc_agent.GUEST_AGENT, effort=None)
                _, _, models = cc_agent._guest_models(config, proxy=True)
                if not models:
                    return "proxy", "unverified"
                if not cc_agent._valid_guest_models(models):
                    return "proxy", "blocked"
        except ERRORS:
            return "proxy", "blocked"
        return "proxy", "passed"

    # The actual launcher can obtain short-lived cloud credentials. Do
    # not call its provider SDK, inspect profiles or read login files.
    if bedrock:
        # Only the bearer is passed directly. Even an ambient key pair
        # depends on the optional SDK successfully resolving it at launch.
        present = bool(os.environ.get("AWS_BEARER_TOKEN_BEDROCK"))
    else:
        present = not alternate and any(os.environ.get(key) for key in ANTHROPIC_FIRST_PARTY_AUTH_VARS)
    return "standalone", "passed" if present else "unverified"


def diagnose(*, probe: bool = False) -> dict:
    """Return fixed labels and hints only, even when a check raises with private details."""
    placement, backend = requested_placement(), requested_backend()
    if placement != "local" or backend != "qemu":
        return _blocked_selection(placement, backend, probe)
    checks: dict[str, str] = {}
    hints = []
    arch = machine = accelerator = None
    tool = None
    try:
        arch, machine, accelerator = AgentVM.host_platform()
        checks["platform"] = "passed"
    except ERRORS:
        checks["platform"] = "blocked"
        hints.append("Use native x86-64 or ARM64 Linux or macOS.")
    checks["qemu"] = checks["accelerator"] = "skipped"
    if arch and accelerator:
        try:
            tool = AgentVM.system_qemu(arch)
            checks["qemu"] = "passed"
        except ERRORS:
            checks["qemu"] = "blocked"
            hints.append("Install unprivileged system QEMU and check executable and directory permissions.")
            if sys.platform == "linux":
                hints.append("Check that QEMU file attributes are readable and no file capabilities are set.")
        try:
            AgentVM.check_accelerator(accelerator)
            if tool:
                if not AgentVM.advertises_accelerator(tool, accelerator):
                    raise ValueError
                checks["accelerator"] = "passed"
        except ERRORS:
            checks["accelerator"] = "blocked"
            hints.append("Enable KVM and grant this user read/write access to /dev/kvm."
                         if accelerator == "kvm" else "Enable HVF and install an HVF-capable signed QEMU.")

    try:
        slots = capacity.limit()
        checks["capacity"] = "passed"
    except SandboxSetupError:
        slots = 0
        checks["capacity"] = "blocked"
        hints.append("Check RAPTOR_CC_VM_MAX_GUESTS, CPU and memory limits in docs/agent-vm.md.")

    checks["protocol"] = checks["signature"] = "skipped"
    try:
        kernel, _ = AgentVM.image_files()
        checks["image"] = "passed"
    except FileNotFoundError:
        checks["image"] = "blocked"
        hints.append("Build the production image and set RAPTOR_CC_VM_DIR to its absolute directory.")
    except ERRORS:
        checks["image"] = "blocked"
        hints.append("Check image ownership and permissions. Use regular single-link production files.")
    else:
        if machine:
            try:
                declared = AgentVM.image_protocol(kernel.parent, machine)
                checks["protocol"] = "declared" if declared else "unverified"
            except ERRORS:
                checks["protocol"] = "blocked"
                hints.append("Rebuild the image with this host architecture and protocol.")
            try:
                seal = agent_vm_trust.verify(kernel.parent, machine)
                checks["signature"] = "verified" if seal is not None else "not_required"
            except ERRORS:
                checks["signature"] = "blocked"
                hints.append("Check the operator signer list, OpenSSH and signed VM release files.")

    try:
        transport = not (cc_transport_disabled() or os.environ.get("RAPTOR_NO_CLAUDE"))
        checks["transport"] = "passed" if transport else "blocked"
        if not transport:
            hints.append("Delegation is administratively disabled. Check operator policy.")
        checks["migration"] = "blocked" if migration_required() else "passed"
    except ERRORS:
        checks["migration"] = "blocked"
    if checks["migration"] == "blocked":
        hints.append("Resolve the legacy provider configuration using docs/llm.md.")
    try:
        policy = "dispatcher-only" if credentials.required() else "allow-standalone"
    except SandboxSetupError:
        policy = "invalid"
        hints.append("Choose dispatcher-only or allow-standalone for RAPTOR_CC_VM_CREDENTIAL_POLICY.")
    route, checks["credentials"] = _credential_route()
    if checks["credentials"] == "blocked":
        hints.append("Check the credential mode, provider, private dispatcher sockets and guest model identifiers.")
    elif checks["credentials"] == "unverified" and policy == "dispatcher-only":
        hints.append("Set an explicit primary model for every delegated job. Token minting is checked at launch.")
    elif checks["credentials"] == "unverified":
        if route == "standalone" and os.environ.get("CLAUDE_CODE_USE_BEDROCK"):
            hints.append("Check the optional botocore installation and Bedrock credential resolution at launch.")
        else:
            hints.append("Confirm a supported standalone credential route or configure the dispatcher.")

    boot = "not_requested"
    if probe:
        boot = "blocked"
        # Credential readiness is independent. A boot needs no network or account.
        if checks["signature"] in ("not_required", "verified") and all(
            checks[key] in ("passed", "declared", "unverified")
            for key in ("platform", "qemu", "accelerator", "capacity", "image", "protocol")
        ):
            try:
                runner.check_guest_boot()
            except (*ERRORS, protocol.ProtocolError):
                boot = "failed"
                hints.append("Check native acceleration and rebuild the production image for this checkout.")
            else:
                boot = "verified"
                checks["protocol"] = "verified"
    if checks["protocol"] == "unverified":
        hints.append("No protocol declaration. Run --probe or rebuild the production image.")
    status = "boot_verified" if boot == "verified" else "static_checks_passed"
    if boot == "failed":
        status = "boot_failed"
    elif "blocked" in checks.values():
        status = "blocked"
    elif "unverified" in checks.values():
        status = "unverified"
    return {
        "schema": 1, "status": status, "placement": placement, "backend": backend,
        "architecture": arch, "accelerator": accelerator,
        "vm_slot_limit": slots,
        "credential_policy": policy, "credential_route": route, "checks": checks, "boot": boot, "remediation": hints,
    }


def _blocked_selection(placement: str, backend: str, probe: bool) -> dict:
    """Do not use a local machine's state to describe a remote request."""
    arch: str | None = None
    checks = {"backend": "blocked"}
    hints = ["Unknown RAPTOR_CC_VM_BACKEND. Check the operator setting."]
    if placement != "local":
        checks = {"placement": "blocked", "backend": "skipped"}
        hints = ["Remote VM placement is unavailable. No worker was contacted."
                 if placement == "remote" else "Unknown RAPTOR_CC_VM_PLACEMENT. Check the operator setting."]
    elif backend == "firecracker":
        from vm.agent.firecracker_check import prerequisites

        arch, checks, hints = prerequisites()
        checks["backend"] = "blocked"
        hints.insert(0, "Firecracker execution is unavailable. Static results cannot authorize a boot.")
    return {
        "schema": 1, "status": "blocked", "placement": placement, "backend": backend, "architecture": arch,
        "accelerator": None, "vm_slot_limit": 0, "credential_policy": "skipped",
        "credential_route": "skipped", "checks": checks,
        "boot": "blocked" if probe else "not_requested", "remediation": hints,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe", action="store_true", help="boot, read the greeting and stop without sending data")
    parser.add_argument("--json", action="store_true", help="print a machine-readable summary")
    args = parser.parse_args(argv)
    report = diagnose(probe=args.probe)
    if args.json:
        print(json.dumps(report, sort_keys=True))
    else:
        print("Agent VM", report["status"].replace("_", " "))
        print("  Placement", report["placement"])
        print("  Backend", report["backend"])
        host = "skipped" if report["placement"] != "local" else report["architecture"] or "unsupported"
        print("  Host", host, report["accelerator"] or "")
        print("  Credential policy", report["credential_policy"])
        print("  Credential route", report["credential_route"])
        for check, value in report["checks"].items():
            print(f"  {check:14} {value}")
        print("  Guest boot    ", report["boot"].replace("_", " "))
        for hint in report["remediation"]:
            print("-", hint)
    return EXIT[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
