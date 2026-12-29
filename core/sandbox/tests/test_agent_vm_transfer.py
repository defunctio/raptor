"""Neither a malicious tree nor guest responses can name arbitrary host files."""

import os
import struct
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from core.sandbox.agent_vm import protocol as wire
from core.sandbox.agent_vm import transfer
from core.source.streams import owned_fd


def snapshot(root, *excluded):
    frames = []
    with owned_fd(transfer.open_root(root)) as fd:
        transfer.snapshot(
            {root: fd}, lambda tag, value: frames.append((tag, value)),
            exclude=set(excluded), deadline=time.monotonic() + 10,
        )
    return frames


def test_snapshot_copies_only_ordinary_input_files(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    (root / "file").write_bytes(b"\x00data")
    for name in (".git", ".claude", ".aws", ".env.local", ".raptor-run.json",
                 ".mcp.json", ".SSH", ".config", ".netrc", "other", "proxy-events.jsonl",
                 "CC-PROXY-SPEND.JSON", "credential-posture.json"):
        (root / name).mkdir()
        (root / name / "excluded").write_text("private")
    outside = tmp_path / "private"
    outside.write_text("private")
    (root / "link").symlink_to(outside)
    (root / "parent").symlink_to(tmp_path, target_is_directory=True)
    (root / "hard").hardlink_to(outside)
    os.mkfifo(root / "pipe")
    os.utime(root / "file", ns=(0, 1_600_000_000_123_456_789))
    mtime = (root / "file").stat().st_mtime_ns
    assert snapshot(root, root / "other") == [
        (b"F", wire.MTIME.pack(mtime) + os.fsencode(root / "file")),
        (b"B", b"\x00data"), (b"F", b""),
    ]


def test_no_symlink_ancestors_or_broad_grants(tmp_path):
    (tmp_path / "dir").mkdir()
    (tmp_path / "alias").symlink_to(tmp_path)
    with pytest.raises(OSError):
        transfer.open_root(tmp_path / "alias" / "dir")
    for path in (Path.home(), Path("/"), Path("relative"), tmp_path / ".."):
        with pytest.raises(wire.ProtocolError):
            transfer.open_root(path)


def test_parent_policy_can_be_staged_but_never_published_by_guest(tmp_path):
    for name in transfer._HOST_FILES:
        (tmp_path / name).write_text(name)
        for proposed in (name, f"{name}/data.md"):
            with pytest.raises(wire.ProtocolError):
                transfer.Result(allow_reports=True).receive(b"F", proposed.encode())
    staged = {data.decode() for tag, data in snapshot(tmp_path) if tag == b"B"}
    assert staged == {
        "pipeline-config-overrides.json", "parent-checklist-pointer.json",
        "selected-findings.json", "validate-postpass.json",
    }


@pytest.mark.parametrize("limit", ["MAX_INPUT", "MAX_ENTRIES"])
def test_snapshot_caps_aggregate_input(tmp_path, monkeypatch, limit):
    (tmp_path / "a").write_bytes(b"a")
    (tmp_path / "b").write_bytes(b"b")
    monkeypatch.setattr(transfer, limit, 1)
    with pytest.raises(wire.ProtocolError, match="limit"):
        snapshot(tmp_path)


@pytest.mark.parametrize("change", ["new bytes here", "new"])
def test_input_change_is_detected(tmp_path, monkeypatch, change):
    original = transfer.open_owned_fd

    @contextmanager
    def changed(fd, mode):
        with original(fd, mode) as stream:
            (tmp_path / "source").write_text(change)
            yield stream

    (tmp_path / "source").write_text("old")
    os.utime(tmp_path / "source", (0, 0))
    monkeypatch.setattr(transfer, "open_owned_fd", changed)
    with pytest.raises(wire.ProtocolError, match="changed"):
        snapshot(tmp_path)


def report(result, path, content=b"written"):
    result.receive(b"F", path)
    result.receive(b"B", content)
    result.receive(b"B", b"")


@pytest.mark.parametrize("bad", [
    b"../escape.md", b"/outside.json", b"a/../b.md", b"sub//report.md", b"dir\\x.txt",
    b"\xff.txt", b"\n.log.md", b"evil.sh", b".hidden/file.md", b"a/./b.txt",
    b"proxy-events.jsonl", b"proxy-events.count.json", b"SANDBOX-summary.json",
    b"cc-proxy-spend.json", b"credential-posture.json", b".raptor-run.json",
    b"x" * 256 + b".md", b"a/" * 16 + b"b.md",
])
def test_bad_report_names_rejected(bad):
    with pytest.raises(wire.ProtocolError):
        transfer.Result(allow_reports=True).receive(b"F", bad)


def test_ungranted_or_badly_framed_output_is_refused():
    with pytest.raises(wire.ProtocolError):
        transfer.Result(allow_reports=False).receive(b"F", b"report.md")
    for sequence in [
        [(b"B", b"")], [(b"R", b"")], [(b"X", b"")],
        [(b"F", b"report.md"), (b"R", bytes(4))],
        [(b"R", bytes(4)), (b"1", b"extra")],
    ]:
        with pytest.raises(wire.ProtocolError):
            result = transfer.Result(allow_reports=True)
            for tag, data in sequence:
                result.receive(tag, data)


def test_report_count_bytes_and_stream_caps(monkeypatch):
    monkeypatch.setattr(transfer, "MAX_OUTPUT", 4)
    monkeypatch.setattr(transfer, "MAX_REPORTS", 2)
    monkeypatch.setattr(wire, "MAX_STREAM", 4)
    result = transfer.Result(allow_reports=True)
    report(result, b"1.json", b"ab")
    report(result, b"2.json", b"cd")
    with pytest.raises(wire.ProtocolError, match="excessive"):
        report(result, b"3.json", b"e")
    result = transfer.Result(allow_reports=True)
    with pytest.raises(wire.ProtocolError, match="byte limit"):
        report(result, b"too-big.json", b"12345")
    for tag in (b"1", b"2"):
        with pytest.raises(wire.ProtocolError, match="stream limit"):
            transfer.Result(allow_reports=False).receive(tag, b"12345")


@pytest.mark.parametrize("other", ["Report.md", "ReporT.md"])
def test_case_collisions_rejected(other):
    result = transfer.Result(allow_reports=True)
    report(result, b"report.md")
    with pytest.raises(wire.ProtocolError, match="duplicate"):
        report(result, other.encode())


@pytest.mark.parametrize(("first", "second"), [
    ("Report.md", "report.md/nested.json"),
    ("Dir/one.txt", "dir/two.md"),
    ("café/one.txt", "cafe\u0301/two.md"),
    ("Dir/one.txt", "Dir/one.txt/nested.md"),
])
def test_directory_aliases_refused_before_publication(tmp_path, first, second):
    result = transfer.Result(allow_reports=True)
    for name in ("valid.md", first, second):
        report(result, name.encode())
    result.receive(b"R", bytes(4))
    with owned_fd(transfer.open_root(tmp_path)) as fd, pytest.raises(wire.ProtocolError, match="conflicting"):
        result.publish(fd)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("name", ["link.txt", "sub/link.txt", "prior.txt"])
def test_no_overwrites_or_traversal_of_prior_entries(tmp_path, name):
    outside = tmp_path / "outside"
    outside.write_text("safe")
    root = tmp_path / "out"
    root.mkdir()
    (root / "prior.txt").write_text("keep")
    (root / "link.txt").symlink_to(outside)
    (root / "sub").symlink_to(tmp_path)
    result = transfer.Result(allow_reports=True)
    report(result, b"first.md")
    report(result, name.encode())
    result.receive(b"R", bytes(4))
    with owned_fd(transfer.open_root(root)) as fd, pytest.raises(wire.ProtocolError):
        result.publish(fd)
    assert outside.read_text() == "safe"
    assert (root / "prior.txt").read_text() == "keep"
    assert not (root / "first.md").exists()
    assert not (tmp_path / "link.txt").exists()


def test_creates_private_reports_only_on_success_using_pinned_root(tmp_path):
    root = tmp_path / "out"
    root.mkdir()
    with owned_fd(transfer.open_root(root)) as fd:
        pinned = tmp_path / "renamed"
        root.rename(pinned)
        root.mkdir()
        for rc in (1, 0):
            result = transfer.Result(allow_reports=True)
            for name in (b"reports/a.txt", b"reports/b.csv", b"report.md"):
                report(result, name)
            result.receive(b"R", struct.pack("!i", rc))
            result.publish(fd)
            if rc:
                assert not list(pinned.iterdir())
    assert not list(root.iterdir())
    assert (pinned / "report.md").read_bytes() == b"written"
    assert (pinned / "reports/a.txt").stat().st_mode & 0o777 == 0o600
    assert (pinned / "reports/b.csv").read_bytes() == b"written"
