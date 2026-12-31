"""Local dashboard contract. Use only the disposable loopback viewer."""

from __future__ import annotations

import http.client
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from urllib.parse import urlsplit

import pytest

from core.sandbox.agent_vm import activity, records
from vm.agent import dashboard


@pytest.fixture
def viewer(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(activity.OPTION, "1")
    with dashboard.Dashboard() as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=3)
            assert not thread.is_alive()


def _get(viewer, target="/v1/activity", method="GET", **headers):
    with closing(http.client.HTTPConnection("127.0.0.1", viewer.server_port, timeout=3)) as conn:
        conn.request(method, target, headers=headers)
        response = conn.getresponse()
        return response.status, response.headers, response.read()


def test_static_routes_and_no_access_log(viewer, tmp_path, capsys):
    url = urlsplit(viewer.link)
    assert viewer.server_address == ("127.0.0.1", viewer.server_port)
    assert url.fragment == viewer.view_key and url.path == "/" and not url.query
    for path, mime in [
        ("/", "text/html"), ("/dashboard.css", "text/css"), ("/dashboard.js", "text/javascript"),
        ("/mark.svg", "image/svg+xml"),
    ]:
        code, headers, body = _get(viewer, path)
        assert code == 200 and headers.get_content_type() == mime
        assert headers["Cache-Control"] == "no-store" and headers["Referrer-Policy"] == "no-referrer"
        assert headers["X-Frame-Options"] == "DENY"
        assert "default-src 'none'" in headers["Content-Security-Policy"]
        assert "connect-src 'self'" in headers["Content-Security-Policy"]
        assert viewer.view_key.encode() not in body
        assert b"https://" not in body
    assert not (tmp_path / ".config").exists()
    assert not any(capsys.readouterr())


@pytest.mark.parametrize("verb", ["POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"])
def test_read_only_no_mutations_or_preflight(viewer, verb):
    code, headers, body = _get(viewer, method=verb, **{"X-VM-View": viewer.view_key})
    assert code == 501 and not body and "Access-Control-Allow-Origin" not in headers


@pytest.mark.parametrize("override", [
    {"Host": "example.invalid"}, {"Origin": "https://example.invalid"}, {"Origin": "null"},
    {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"},
    {"X-VM-View": "fixture"}, {"X-VM-View": ""},
])
def test_viewer_rejects_any_other_origin_or_view_key(viewer, override, monkeypatch, capsys):
    monkeypatch.setattr(viewer, "sample", lambda: pytest.fail("data read without local authorization"))
    code, headers, body = _get(viewer, **{"X-VM-View": viewer.view_key, **override})
    assert code == 403 and not body and "Access-Control-Allow-Origin" not in headers
    assert _get(viewer)[0] == 403
    assert not any(capsys.readouterr())


def test_reading_existing_metrics_never_creates_state_or_exposes_secrets(viewer, tmp_path):
    headers = {"X-VM-View": viewer.view_key, "Origin": "http://" + viewer.authority, "Sec-Fetch-Site": "same-origin"}
    assert json.loads(_get(viewer, **headers)[-1])["state"] == "missing"
    assert not (tmp_path / ".config").exists()
    trace = records.Trace()
    trace.revision = "b" * 40
    trace.manifest = "a" * 64
    trace.sent(b"J", b"private-prompt")
    trace.sent(b"B", b"private-file")
    trace.move("running")
    first = json.loads(_get(viewer, **headers)[-1])["jobs"][0]
    assert first["phase"] == "running"
    trace.finish("completed")
    folder = tmp_path / ".config" / "raptor" / "vm-activity"
    sample, = folder.iterdir()
    before = sample.read_bytes()
    with ThreadPoolExecutor(max_workers=4) as pool:
        answers = list(pool.map(lambda _: _get(viewer, **headers), range(12)))
    for code, response, body in answers:
        assert code == 200 and response.get_content_type() == "application/json"
        assert all(marker.encode() not in body for marker in (
            "private-", str(tmp_path), trace.revision, trace.manifest, sample.stem, viewer.view_key,
        ))
        end, = json.loads(body)["jobs"]
        assert end["phase"] == "stopped" and end["id"] == first["id"]
    assert list(folder.iterdir()) == [sample] and sample.read_bytes() == before
    assert _get(viewer, "/v1/activity?private-fixture", **headers)[0] == 404
    assert _get(viewer, "/other", **headers)[0] == 404
