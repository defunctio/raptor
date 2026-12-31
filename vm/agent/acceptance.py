"""Run only on a trusted, disposable host. Emit one public-safe JSON summary."""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SUITE = "core/sandbox/tests/test_agent_vm_native.py"
CASES = {
    "test_guest_with_child_route[standalone]": "standalone",
    "test_guest_with_child_route[project]": "project",
    "test_guest_with_child_route[fresh]": "fresh",
    "test_guest_with_denied_connect": "denied_connection",
    "test_guest_dispatch[skill]": "skill",
    "test_guest_dispatch[review]": "review",
    "test_guest_dispatch[build]": "build_advice",
    "test_timeout_reaps_machine[deadline]": "deadline",
    "test_timeout_reaps_machine[batch-interrupt]": "interruption",
}


def _summarize(report: Path, requested: str, returncode: int) -> dict:
    """Only copy fixed labels and verified counts. JUnit can contain private data."""
    cases = ET.parse(report).findall(".//testcase")
    outcomes = dict.fromkeys(CASES.values(), "missing")
    observed: list[str] = []
    alive: list[int] = []
    for case in cases:
        label = CASES.get(case.get("name", ""))
        if not label or outcomes[label] != "missing":
            raise ValueError("unexpected or repeated case")
        properties = {p.get("name"): p.get("value") for p in case.findall("./properties/property")}
        launched = properties.get("vm_launches") == "1"
        accelerator = properties.get("vm_accelerator")
        dead = properties.get("vm_survivors") == "0"
        if launched and properties.get("vm_survivors") in ("0", "1"):
            alive.append(int(not dead))
        if launched and accelerator in ("kvm", "hvf", "tcg"):
            observed.append(accelerator)
        if case.find("skipped") is not None:
            outcomes[label] = "skipped"
        elif (launched and dead and accelerator == requested and case.find("failure") is None
              and case.find("error") is None):
            outcomes[label] = "passed"
        else:
            outcomes[label] = "failed"
    passed = returncode == 0 and all(v == "passed" for v in outcomes.values())
    return {
        "status": "passed" if passed else "failed",
        "accelerator": observed[0] if len(set(observed)) == 1 else None,
        "checks": outcomes,
        "confirmed_boots": len(observed),
        "surviving_guest_groups": sum(alive) if len(alive) == len(CASES) else None,
    }


def _git(*args: str) -> str:
    return subprocess.check_output(
        ["git", *args], cwd=ROOT, text=True, stderr=subprocess.DEVNULL, timeout=30,
    ).strip()


def _trusted(commit: str) -> bool:
    # Admission is the operator's responsibility, before checkout. A public
    # PR must never schedule a job on a host with a privileged device.
    return bool(
        not os.environ.get("GITHUB_ACTIONS")
        and not os.environ.get("GITHUB_EVENT_NAME")
        and re.fullmatch("[0-9a-f]{40}", commit)
        and _git("rev-parse", "HEAD") == commit
        and not _git("status", "--porcelain", "--untracked-files=normal")
    )


def _hypervisor(arch: str, requested: str, override: Path | None) -> Path | None:
    from core.config.agent_vm import AgentVM

    if requested == "tcg":
        qemu = override or shutil.which(f"qemu-system-{arch}")
        if not qemu:
            return None
        tool = Path(qemu).resolve(strict=True)
    else:
        # Reuse the production binary search, trust and KVM access checks.
        tool, _, native = AgentVM.host_hypervisor()
        if requested != native or override is not None:
            return None
    return tool if AgentVM.advertises_accelerator(tool, requested) else None


def _exercise(work: Path, qemu: Path, requested: str, arch: str) -> dict:
    from core.sandbox.agent_vm import capacity

    report = work / "results.xml"
    home = work / "home"
    home.mkdir(mode=0o700)
    # Drop CLI settings, provider variables, test selection and plugin options.
    env = {
        **capacity.operator_env(),
        "PATH": f"{Path(sys.executable).parent}:{os.defpath}", "HOME": str(home),
        "TMPDIR": str(work), "XDG_DATA_HOME": str(home / "data"),
        "RAPTOR_DIR": str(ROOT), "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "AGENT_VM_TEST_IMAGE": str(work / "probe"), "AGENT_VM_TEST_ARCH": arch,
        "AGENT_VM_TEST_ACCEL": requested, "AGENT_VM_TEST_QEMU": str(qemu),
    }
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-m", "pytest", "-p", "no:cacheprovider",
         "-o", "junit_family=xunit1", "--junitxml", str(report), "-m", "integration", SUITE],
        cwd=ROOT, env=env, timeout=2400, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return _summarize(report, requested, proc.returncode)


def run(commit: str, *, emulated: bool, qemu: Path | None = None) -> dict:
    host = {"linux": "linux", "darwin": "macos"}.get(sys.platform, "unsupported")
    arch = platform.machine().lower()
    if arch == "arm64":
        arch = "aarch64"
    if arch not in ("x86_64", "aarch64"):
        arch = "unsupported"
    native = {"linux": "kvm", "macos": "hvf"}.get(host, "")
    requested = "tcg" if emulated else native
    summary = {
        "schema": 1, "revision": None, "host": host, "architecture": arch,
        "mode": "emulated" if emulated else "native", "requested_accelerator": requested or None,
        "accelerator": None, "surviving_guest_groups": None, "confirmed_boots": 0,
    }
    try:
        if (qemu and not emulated) or not _trusted(commit):
            return dict(summary, status="refused", reason="trusted_checkout_required")
        summary["revision"] = commit
        if not native or arch == "unsupported":
            return dict(summary, status="unavailable", reason="unsupported_host")
        sys.path.insert(0, str(ROOT))
        from core.config.agent_vm import PlacementError, check_local_qemu
        from core.sandbox.agent_vm import capacity
        from core.sandbox.agent_vm.protocol import PROBE_VERSION
        from core.sandbox.errors import SandboxSetupError

        try:
            check_local_qemu()
            capacity.operator_env()
        except PlacementError:
            return dict(summary, status="refused", reason="placement_blocked")
        except ValueError:
            return dict(summary, status="refused", reason="backend_blocked")
        except SandboxSetupError:
            return dict(summary, status="refused", reason="invalid_guest_limit")
        summary["protocol"] = PROBE_VERSION.decode("ascii")
        tool = _hypervisor(arch, requested, qemu)
    except (OSError, ValueError, subprocess.SubprocessError):
        tool = None
    if not summary["revision"]:
        return dict(summary, status="refused", reason="checkout_unverified")
    if not tool:
        return dict(summary, status="unavailable", reason="hypervisor_unavailable")
    if not shutil.which("docker"):
        return dict(summary, status="unavailable", reason="builder_unavailable")
    phase = "build"
    try:
        with tempfile.TemporaryDirectory(prefix="vm-accept-") as temp:
            work = Path(temp).resolve()
            subprocess.run(
                [str(ROOT / "vm/agent/build"), "--probe", str(work / "probe")],
                check=True, cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=1800,
            )
            if not _trusted(commit) or not (work / "probe/probe-only").is_file():
                return dict(summary, status="refused", reason="probe_or_checkout_changed")
            phase = "exercise"
            # The probe subprocess uses a fresh environment.
            check_local_qemu()
            results = _exercise(work, tool, requested, arch)
            if not _trusted(commit):
                return dict(summary, status="refused", reason="checkout_changed")
            summary.update(results)
    except SandboxSetupError:
        return dict(summary, status="refused", reason="invalid_guest_limit")
    except (OSError, ValueError, subprocess.SubprocessError, ET.ParseError):
        return dict(summary, status="failed", reason=f"{phase}_failed")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trusted-commit", required=True, help="independently reviewed full Git SHA")
    parser.add_argument("--emulated", action="store_true", help="run a separate TCG test")
    parser.add_argument("--tcg-qemu", type=Path, help="optional test executable for --emulated only")
    options = parser.parse_args()
    if options.tcg_qemu and not options.emulated:
        parser.error("--tcg-qemu requires --emulated")
    try:
        result = run(options.trusted_commit, emulated=options.emulated, qemu=options.tcg_qemu)
    except KeyboardInterrupt:
        result = {"status": "failed", "reason": "operator_interrupt"}
    print(json.dumps(result, sort_keys=True))
    return {"passed": 0, "unavailable": 2, "refused": 3, "failed": 1}[result["status"]]


if __name__ == "__main__":
    sys.exit(main())
