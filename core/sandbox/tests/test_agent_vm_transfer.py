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


def test_single_file_grant_refuses_special_and_filtered_inputs(tmp_path):
    (tmp_path / "real").write_text("data")
    (tmp_path / "alias").symlink_to("real")
    (tmp_path / "hard").hardlink_to(tmp_path / "real")
    (tmp_path / ".env.local").write_text("private")
    os.mkfifo(tmp_path / "fifo")
    for path in tmp_path.iterdir():
        with pytest.raises(wire.ProtocolError):
            transfer.open_root(path, allow_file=True)


def test_snapshot_rechecks_current_config_after_root_admission(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    config = source / "custom.json"
    config.write_text("synthetic")
    sent = []
    with owned_fd(transfer.open_root(source)) as fd:
        denied = transfer.protected_objects([source])
        monkeypatch.setenv("RAPTOR_CONFIG", str(config))
        with pytest.raises(wire.ProtocolError, match="protected credential"):
            transfer.snapshot(
                {source: fd}, lambda tag, data: sent.append(data), exclude=set(),
                deadline=time.monotonic() + 10, denied=denied,
            )
    assert not sent


@pytest.mark.parametrize("which", ["root", "directory", "file"])
def test_protected_identity_is_checked_throughout_walk(tmp_path, which):
    directory = tmp_path / "dir"
    directory.mkdir()
    file = directory / "input"
    file.write_text("private")
    info = {"directory": directory, "file": file, "root": tmp_path}[which].stat()
    sent = []
    with (owned_fd(transfer.open_root(tmp_path)) as fd,
          pytest.raises(wire.ProtocolError, match="credential object")):
        transfer.snapshot(
            {tmp_path: fd}, lambda tag, data: sent.append(data), exclude=set(),
            deadline=time.monotonic() + 10, denied=frozenset({(info.st_dev, info.st_ino)}),
        )
    assert not sent


def test_parent_policy_can_be_staged_but_never_published_by_guest(tmp_path):
    for name in wire.HOST_FILES:
        (tmp_path / name).write_text(name)
        for proposed in (name, f"{name}/data.md"):
            with pytest.raises(wire.ProtocolError):
                transfer.Result(allow_reports=True).receive(b"F", proposed.encode())
    staged = {data.decode() for tag, data in snapshot(tmp_path) if tag == b"B"}
    assert staged == {
        "pipeline-config-overrides.json", "parent-checklist-pointer.json",
        "selected-findings.json", "validate-postpass.json", "checklist.json", "checklist",
    }


def test_explicit_prior_run_grants_no_current_or_legacy_audit_evidence(tmp_path):
    from core.sandbox.evidence import AUDIT_SUBDIR

    (tmp_path / wire.RUN_RECORD).write_text("host")
    (tmp_path / "selected-findings.json").write_text("selected")
    for audit in (AUDIT_SUBDIR, AUDIT_SUBDIR.upper()):
        directory = tmp_path / audit
        directory.mkdir(exist_ok=True)
        (directory / "private.jsonl").write_text("audit")
    for name in (".sandbox-denials.jsonl", ".sandbox-observe.jsonl",
                 "sandbox-triage-deep.json", "SANDBOX-TRIAGE-DEEP.json"):
        (tmp_path / name).write_text("parent")
        with pytest.raises(wire.ProtocolError):
            transfer.Result(allow_reports=True).receive(b"F", name.encode())
    assert [data for tag, data in snapshot(tmp_path) if tag == b"B"] == [b"selected"]


def test_validation_finalizer_evidence_does_not_drop_valid_reports(tmp_path, monkeypatch):
    from core.run.metadata import _finalize_egress_summary
    from core.sandbox.agent_vm import guest

    work = tmp_path / "guest"
    out = tmp_path / "host"
    work.mkdir()
    out.mkdir()
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    # Legacy helpers can write activity even in the absence of any events.
    _finalize_egress_summary(work)
    assert (work / "sandbox-activity.txt").is_file()
    (work / "validation-report.md").write_text("complete")
    (work / "SANDBOX-TRIAGE.JSON").write_text("guest-only")
    (work / "sandbox-triage-deep.json").write_text("guest-only")
    (work / "proxy-events.jsonl").mkdir()
    (work / "proxy-events.jsonl" / "file.md").write_text("guest-only")
    result = transfer.Result(allow_reports=True)
    monkeypatch.setattr(guest, "_send", lambda fd, tag, data=b"": result.receive(tag, data))
    guest._export(-1, work, set())
    result.receive(b"R", bytes(4))
    with owned_fd(transfer.open_root(out)) as fd:
        result.publish(fd)
    assert list(out.iterdir()) == [out / "validation-report.md"]
    assert (out / "validation-report.md").read_text() == "complete"


@pytest.mark.parametrize("project", [False, True])
def test_guest_checklist_rebuild_never_collides_with_reports(tmp_path, monkeypatch, project):
    from core.sandbox.agent_vm import guest

    root = tmp_path / "work"
    host = tmp_path / "run"
    host.mkdir()
    if project:
        (host / "checklist.json").symlink_to("../checklist.json")
    monkeypatch.setattr(guest, "_withhold_run_record", lambda output: None)
    monkeypatch.setattr(guest.os, "chown", lambda *args: None)
    monkeypatch.setattr(guest, "_expect", lambda *args: b"")
    staged = guest._stage(-1, {
        "roots": [str(root)], "output": str(root), "system_prompt": None,
        "file_target": None,
    })
    (root / "checklist.json").write_text("rebuilt")
    (root / "checklist").mkdir()
    (root / "checklist" / "index.json").write_text("rebuilt")
    (root / "validation-report.md").write_text("ok")
    result = transfer.Result(allow_reports=True)
    monkeypatch.setattr(guest, "_send", lambda fd, tag, data=b"": result.receive(tag, data))
    guest._export(-1, root, staged)
    result.receive(b"R", bytes(4))
    with owned_fd(transfer.open_root(host)) as fd:
        result.publish(fd)
    assert (host / "validation-report.md").read_text() == "ok"
    assert (host / "checklist.json").is_symlink() is project
    assert not (host / "checklist.json").is_file()
    assert not (host / "checklist").exists()
    for name in (b"checklist.json", b"Checklist/index.json"):
        with pytest.raises(wire.ProtocolError):
            transfer.Result(allow_reports=True).receive(b"F", name)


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
