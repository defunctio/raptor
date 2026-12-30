"""Prepare and validate manual provider worksheets, entirely offline."""

from __future__ import annotations

import json
import re
import sys

MODES = ("proxy", "standalone")
CHECKS = (
    "skill", "review", "build_advice", "credential_scope", "model_routing",
    "usage", "revocation", "cancellation", "teardown",
)
LIMIT = 4096


def template(mode: str) -> dict:
    if mode not in MODES:
        raise ValueError
    return {
        "mode": mode,
        "revision": None,
        "cli_version": None,
        "provider": None,
        "approved_account": False,
        "approved_budget": False,
        "synthetic_only": False,
        "production_guest": False,
        "checks": dict.fromkeys(CHECKS, "unverified"),
    }


def _unique(pairs: list[tuple]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def summarize(raw: bytes) -> dict:
    """Whitelist public fields. No raw exception, note or identifier is echoed."""
    if len(raw) > LIMIT:
        raise ValueError
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(data, dict) or data.keys() != template("proxy").keys():
        raise ValueError
    mode, revision, version = data["mode"], data["revision"], data["cli_version"]
    if mode not in MODES or data["provider"] not in (None, "anthropic", "bedrock"):
        raise ValueError
    if revision is not None and (
        not isinstance(revision, str) or not re.fullmatch("[a-f0-9]{40}", revision)
    ):
        raise ValueError
    if version is not None and (
        not isinstance(version, str) or not re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,5}){2}", version)
    ):
        raise ValueError
    checks = data["checks"]
    if not isinstance(checks, dict) or checks.keys() != set(CHECKS):
        raise ValueError
    if any(value not in ("passed", "failed", "unverified") for value in checks.values()):
        raise ValueError
    gates = [data[key] for key in ("approved_account", "approved_budget", "synthetic_only", "production_guest")]
    if any(type(value) is not bool for value in gates):
        raise ValueError
    if any(value != "unverified" for value in checks.values()):
        if not (all(gates) and revision and version and data["provider"]):
            raise ValueError
    status = "passed"
    if "failed" in checks.values():
        status = "failed"
    elif "unverified" in checks.values():
        status = "unverified"
    return {
        "evidence": "operator_report", "status": status, "mode": mode,
        "revision": revision, "cli_version": version, "provider": data["provider"],
        "checks": {key: checks[key] for key in CHECKS},
    }


def main(args: list[str]) -> int:
    if len(args) == 2 and args[0] == "--template" and args[1] in MODES:
        print(json.dumps(template(args[1]), indent=2))
        return 0
    if args != ["--summarize"]:
        print("Use --template proxy, --template standalone or --summarize with stdin.", file=sys.stderr)
        return 2
    try:
        result = summarize(sys.stdin.buffer.read(LIMIT + 1))
    except (OSError, ValueError, RecursionError):
        print("Invalid worksheet. Check the template and prerequisites.", file=sys.stderr)
        return 2
    print(json.dumps(result, separators=(",", ":")))
    return {"passed": 0, "failed": 1, "unverified": 3}[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
