"""Only generated files participate in the input reuse comparison."""

import json
import os
from concurrent.futures import CancelledError
from contextlib import nullcontext
from dataclasses import FrozenInstanceError, replace
from types import SimpleNamespace

import pytest

from core.sandbox.agent_vm import protocol as wire
from core.sandbox.agent_vm import transfer
from vm.agent import snapshot_check as study


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("RAPTOR_CONFIG", raising=False)
    monkeypatch.setattr(study, "_guard_key_launch", lambda f: f)
    monkeypatch.setattr(study, "existing_key_launch_exclusions", lambda: ())
    monkeypatch.setattr(study.benchmark, "LAYOUTS", {"small": (4, 32), "large": (1, 128)})
    return study._create(tmp_path / "example", 4, 32)


def test_fresh_reads_and_equivalence_in_every_case(fixture, monkeypatch, tmp_path):
    calls = []
    original = transfer.snapshot

    def record(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(transfer, "snapshot", record)
    report = study._local(tmp_path, 2)
    assert len(calls) == 112 and report["equivalent_views"] == 56
    assert str(tmp_path) not in json.dumps(report, allow_nan=False)
    for name, rows in report["profiles"].items():
        count, size = study.benchmark.LAYOUTS[name]
        assert rows["unchanged"]["hits"] == rows["timestamp"]["hits"] == count
        assert rows["edited"]["hypothetical_miss_bytes"] == size
        assert rows["deleted"]["body_bytes"] == (count - 1) * size
        assert rows["restored"]["hits"] == rows["readmitted"]["hits"] == count - 1
        assert rows["single"]["visible"] == 1
        assert rows["extra_repeat"]["retained"] == count
        assert rows["extra_repeat"]["hypothetical_miss_bytes"] == 2 * size
        assert rows["other_project"]["hits"] == rows["return"]["hits"] == 0
        for row in rows.values():
            assert row["fresh_guest_bytes"] == row["hypothetical_miss_bytes"] + row["bytes_to_restore"]


def test_reuse_only_the_body_even_if_timestamps_move_backwards(fixture):
    model = study._Comparison()
    old, _ = model.compare(fixture)
    path = fixture.target / "0000.bin"
    name = "input/0000.bin"
    os.utime(path, ns=(1, 1))
    new, row = model.compare(fixture)
    assert row["hits"] == 4 and new[name].data == old[name].data
    assert new[name].mtime == path.stat().st_mtime_ns < old[name].mtime
    stamp = new[name].mtime
    path.write_bytes(study._body(4, 32))
    os.utime(path, ns=(stamp, stamp))
    changed, row = model.compare(fixture)
    assert changed[name].mtime == stamp and changed[name].data != new[name].data
    assert row["hits"] == 3 and row["hypothetical_miss_bytes"] == 32


def test_visible_does_not_imply_retainable(fixture):
    name = "input/0000.bin"
    path = fixture.target / "0000.bin"
    model = study._Comparison()
    model.compare(fixture)
    path.write_bytes(b"unrecognized fixture")
    grant = replace(fixture, extra=True)
    view, row = model.compare(grant)
    assert name in view and row["retained"] == 3
    assert set(view) - model.previous.blobs.keys() == {name, "input/prior/note.txt", "work/seed.txt"}
    assert all(item.data != b"excluded fixture" for item in view.values())
    assert "input/link" not in view and "input/.env.local" not in view
    assert "input/prior/sandbox-activity.txt" not in view
    assert "input/prior/checklist.lock" not in view and "work/checklist.lock" not in view


def test_project_epoch_changes_even_with_identical_path_inodes_and_bytes(fixture):
    model = study._Comparison()
    first, _ = model.compare(fixture)
    other = replace(fixture, project=replace(fixture.project, epoch=object()))
    second, row = model.compare(other)
    assert first == second and not row["hits"]
    assert model.compare(fixture)[1]["hits"] == 0


def test_project_root_replacement_drops_hints(fixture):
    model = study._Comparison()
    model.compare(fixture)
    folder = fixture.target
    folder.rename(folder.parent / "retired")
    folder.mkdir()
    (folder / "0000.bin").write_bytes(study._body(0, 32))
    current, row = model.compare(fixture)
    assert set(current) == {"input/0000.bin"} and not row["hits"]


def test_immutable_entry_and_bad_digest_fail_closed(fixture):
    model = study._Comparison()
    model.compare(fixture)
    retained = model.previous
    with pytest.raises(TypeError):
        retained.blobs["input/0000.bin"] = (b"", b"")
    with pytest.raises(FrozenInstanceError):
        retained.scope = ()
    altered = dict(retained.blobs)
    name = "input/0000.bin"
    altered[name] = altered[name][0], b"changed"
    model.previous = replace(retained, blobs=altered)
    with pytest.raises(ValueError):
        model.compare(fixture)
    assert model.previous is None


@pytest.mark.parametrize("limit", ["MAX_FILE", "MAX_INPUT", "MAX_ENTRIES", "LIMIT", "MAX_FILES"])
def test_caps_are_charged_before_hits_can_help(fixture, monkeypatch, limit):
    model = study._Comparison()
    model.compare(fixture)
    module = {"MAX_FILE": wire, "MAX_INPUT": transfer, "MAX_ENTRIES": transfer}.get(limit, study)
    monkeypatch.setattr(module, limit, 1)
    with pytest.raises((ValueError, wire.ProtocolError)):
        model.compare(fixture)
    assert model.previous is None


@pytest.mark.parametrize("phase", ["before", "capture", "second_read", "lookup", "last_check"])
def test_cancellation_drops_all_retained_state(fixture, monkeypatch, phase):
    model = study._Comparison()
    model.compare(fixture)
    original = study._read
    reads = calls = after_reads = 0

    def record(*args, **kwargs):
        nonlocal reads
        view = original(*args, **kwargs)
        reads += 1
        return view

    def cancel():
        nonlocal calls, after_reads
        calls += 1
        if reads == 2:
            after_reads += 1
        if (phase == "before" and calls == 1 or phase == "capture" and calls == 4
                or phase == "second_read" and reads == 1 or phase == "lookup" and reads == 2
                or phase == "last_check" and after_reads == 5):
            raise CancelledError

    monkeypatch.setattr(study, "_read", record)
    with pytest.raises(CancelledError):
        model.compare(fixture, cancel)
    assert model.previous is None
    assert model.compare(fixture)[1]["hits"] == 0


@pytest.mark.parametrize("change", ["file", "target", "config", "key", "symlink", "hardlink"])
def test_policy_and_target_changes_override_old_matches(fixture, monkeypatch, change):
    model = study._Comparison()
    model.compare(fixture)
    path = fixture.target / "0000.bin"
    if change == "config":
        monkeypatch.setenv("RAPTOR_CONFIG", str(path))
    elif change == "key":
        info = path.stat()
        monkeypatch.setattr(study, "existing_key_launch_exclusions", lambda: [(info.st_dev, info.st_ino, 0)])
    elif change in ("symlink", "hardlink"):
        held = fixture.project.root / "hidden"
        path.rename(held)
        if change == "symlink":
            path.symlink_to(held)
        else:
            path.hardlink_to(held)
        visible, row = model.compare(fixture)
        assert "input/0000.bin" not in visible
        assert row["hits"] == 3 and len(model.previous.blobs) == 3
        return
    else:
        original = study._read
        reads = 0

        def change_after_capture(*args, **kwargs):
            nonlocal reads
            view = original(*args, **kwargs)
            reads += 1
            if reads == 2:
                if change == "target":
                    fixture.target.rename(fixture.project.root / "retired")
                    fixture.target.mkdir()
                else:
                    stamp = path.stat().st_mtime_ns
                    replacement = fixture.project.root / "replacement"
                    replacement.write_bytes(study._body(4, 32))
                    os.utime(replacement, ns=(stamp, stamp))
                    replacement.replace(path)
            return view

        monkeypatch.setattr(study, "_read", change_after_capture)
    with pytest.raises((ValueError, wire.ProtocolError)):
        model.compare(fixture)
    assert model.previous is None


def test_cancellation_summary_contains_no_fixture_or_private_data(monkeypatch):
    def cancelled(root, repetitions):
        assert root.is_dir() and root.stat().st_mode & 0o077 == 0
        assert "PRIVATE_EXAMPLE" not in os.environ
        seen.append(root)
        raise CancelledError("private example")

    seen = []
    monkeypatch.setenv("PRIVATE_EXAMPLE", "private example")
    monkeypatch.setattr(study, "_local", cancelled)
    assert study.evaluate(1) == {"schema": 1, "mode": "generated", "cache_enabled": False, "status": "failed"}
    assert os.environ["PRIVATE_EXAMPLE"] == "private example"
    assert len(seen) == 1 and not seen[0].exists()
    assert all(study.evaluate(count)["status"] == "refused" for count in (0, 11))


@pytest.mark.parametrize("failure", ["", "exit", "stderr", "duplicate", "malformed"])
def test_guest_evidence_requires_every_full_view_and_fresh_boot(fixture, short_sock_dir, monkeypatch, failure):
    monkeypatch.setattr(study.benchmark, "_observe", lambda *args: nullcontext())
    requests = []

    def boot(cmd, *, target, prompt, dispatcher, env, proxy_hosts, recheck, **kwargs):
        assert cmd == [wire.AGENT] and not env and not proxy_hosts
        assert dispatcher.is_socket() and not recheck()
        request = json.loads(prompt)
        assert request["workload"] == "snapshot-view" and request["target"] == str(target)
        assert len(request["view"]) == 64 and str(short_sock_dir) not in request["view"]
        requests.append(request)
        serial = 1 if failure == "duplicate" else len(requests)
        identity = f"{serial:08x}-aaaa-4000-9000-bbbbbbbbbbbb\n"
        return SimpleNamespace(stdout="bad" if failure == "malformed" else identity,
                               returncode=int(failure == "exit"), stderr="error" if failure == "stderr" else "")

    monkeypatch.setattr(study.runner, "run_agent_vm", boot)
    if failure:
        with pytest.raises(ValueError):
            study._guests(None, short_sock_dir, 1)
    else:
        report = study._guests(None, short_sock_dir, 1)
        assert report["confirmed_boots"] == len(requests) == 5
        assert report["transfer"] == "full" and not report["cache_enabled"]
        assert requests[0]["view"] == requests[1]["view"]
        assert len({request["view"] for request in requests}) == 4
        assert str(short_sock_dir) not in json.dumps(report) and "bbbbbbbb" not in json.dumps(report)
