"""Compare the offline guide with the local runtime and pinned Git objects."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

GUIDE = Path(__file__).resolve().parents[1]
ROOT = GUIDE.parents[1]
sys.path.insert(0, str(ROOT))

from core.config.agent_vm import AgentVM
from core.sandbox.agent_vm import protocol as wire
from core.sandbox.agent_vm import runner, transfer

SOURCE = GUIDE / "src"
REFERENCE = SOURCE / "runtime.json"
MIB = 1024 * 1024
REVISION = "f8368fd451cd6d2b96af4aa4b91c6ab3d1596b1e"


def reference() -> dict:
    command = runner._command(AgentVM(Path("qemu"), Path("kernel"), Path("initrd"), "q35", "kvm"))
    cases = [
        (b"V", wire.VERSION, 0),
        (b"J", json.dumps({
            "args": [], "env": {}, "prompt": "", "file_target": None, "system_prompt": None,
            "timeout": 60, "roots": ["/sample"], "output": None,
        }).encode(), 0),
        (b"F", wire.MTIME.pack(0) + b"/sample/note.txt", 0),
        (b"B", b"example\n", 0),
        (b"A", b"", 0), (b"G", b"", 0),
        (b"O", b"", 1), (b"D", b"example", 1), (b"C", b"", 1),
        (b"1", b"output\n", 0), (b"2", b"warning\n", 0),
        (b"F", b"report.md", 0), (b"B", b"", 0),
        (b"R", bytes(4), 0), (b"X", b"", 0),
    ]
    limits = {
        "header": wire.HEADER.size, "mtime": wire.MTIME.size, "port": wire.PORT,
        "streams": wire.MAX_CONNECTIONS, "chunkKiB": wire.CHUNK // 1024,
        "pendingMiB": wire.MAX_PENDING // MIB, "jobMiB": wire.MAX_JOB // MIB,
        "fileMiB": wire.MAX_FILE // MIB, "pipeMiB": wire.MAX_STREAM // MIB,
        "inputMiB": transfer.MAX_INPUT // MIB, "entries": transfer.MAX_ENTRIES,
        "reports": transfer.MAX_REPORTS, "outputMiB": transfer.MAX_OUTPUT // MIB,
        "suffixes": sorted(wire.REPORT_SUFFIXES), "bootSeconds": runner._BOOT_TIMEOUT_S,
        "vcpus": int(command[command.index("-smp") + 1]),
        "memoryMiB": int(command[command.index("-m") + 1]),
    }
    return {
        "revision": REVISION, "version": wire.VERSION.decode(), "probe": wire.PROBE_VERSION.decode(),
        "limits": limits,
        "examples": [
            [tag.decode(), channel, len(payload), wire.frame(tag, payload, channel)[:wire.HEADER.size].hex()]
            for tag, payload, channel in cases
        ],
    }


def check_sources() -> None:
    local = {**os.environ, "GIT_NO_LAZY_FETCH": "1"}
    text = "\n".join(path.read_text() for path in SOURCE.glob("*.js"))
    files = set(re.findall(r"""['"]((?:core|packages|docs)/[a-zA-Z0-9_./-]+\.(?:py|md))['"]""", text))
    if not files or "github+'/blob/'+revision+'/'+file" not in text:
        raise SystemExit("Missing pinned source links")
    for file in sorted(files):
        subprocess.run(["git", "cat-file", "-e", f"{REVISION}:{file}"], cwd=ROOT, check=True, env=local)
    history = re.findall(r"""['"]([0-9a-f]{40})['"]""", (SOURCE / "build.js").read_text())
    if not history:
        raise SystemExit("No pinned review history")
    for commit in history:
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", commit, REVISION], cwd=ROOT, check=True, env=local,
        )
    for name in ("protocol", "transfer"):
        file = f"core/sandbox/agent_vm/{name}.py"
        pinned = subprocess.check_output(["git", "show", f"{REVISION}:{file}"], cwd=ROOT, env=local)
        if (ROOT / file).read_bytes() != pinned:
            raise SystemExit(f"Review changes to {file} and update the source pin")
    if re.search(r"raptor-agent-vm/\d+", text):
        raise SystemExit("Use the generated protocol version in the guide")
    print(f"Checked {len(files)} source paths at {REVISION[:7]}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="refresh examples after reviewing the pin")
    options = parser.parse_args()
    doc = reference()
    check_sources()
    if options.write:
        REFERENCE.write_text(json.dumps(doc, indent=2) + "\n")
    elif json.loads(REFERENCE.read_bytes()) != doc:
        raise SystemExit("Guide drift in revision, protocol, frame headers or limits")
    print(f"Verified {len(doc['examples'])} frame headers and {len(doc['limits'])} runtime limits")


if __name__ == "__main__":
    main()
