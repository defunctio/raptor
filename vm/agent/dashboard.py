"""Read-only VM activity viewer for the local operator. Start from a trusted checkout."""

from __future__ import annotations

import argparse
import json
import secrets
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.sandbox.agent_vm import activity

_ASSETS = Path(__file__).with_name("dashboard_assets")
_Request = socket.socket | tuple[bytes, socket.socket]
_FILES = {
    "/": ("index.html", "text/html"),
    "/dashboard.css": ("dashboard.css", "text/css"),
    "/dashboard.js": ("dashboard.js", "text/javascript"),
    "/mark.svg": ("mark.svg", "image/svg+xml"),
}
_POLICY = (
    "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'; "
    "script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'"
)


class Dashboard(ThreadingHTTPServer):
    """Fixed loopback binding and a new view secret and label salt per invocation."""

    def __init__(self, port: int = 0) -> None:
        self.assets = {route: ((_ASSETS / name).read_bytes(), kind) for route, (name, kind) in _FILES.items()}
        self.view_key = secrets.token_urlsafe(32)
        self._salt = secrets.token_bytes(32)
        self._connections = threading.BoundedSemaphore(12)
        self._reading = threading.Lock()
        super().__init__(("127.0.0.1", port), _Handler)
        self.authority = f"127.0.0.1:{self.server_port}"

    @property
    def link(self) -> str:
        # URL fragments stay out of HTTP request targets. The viewer removes
        # the fragment immediately and keeps the key only in page memory.
        return f"http://{self.authority}/#{self.view_key}"

    def sample(self) -> bytes:
        with self._reading:
            return json.dumps(activity.snapshot(self._salt), allow_nan=False, separators=(",", ":")).encode("ascii")

    def process_request(self, request: _Request, client_address: tuple) -> None:
        if not isinstance(request, socket.socket):
            raise TypeError("TCP is required")
        if not self._connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            request.settimeout(3)
            super().process_request(request, client_address)
        except BaseException:
            self._connections.release()
            raise

    def process_request_thread(self, request: _Request, client_address: tuple) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connections.release()

    def handle_error(self, request: _Request, client_address: tuple) -> None:
        # Connection resets and malformed requests do not belong in the terminal.
        pass


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        # No access log, including for parser failures and unsupported verbs.
        pass

    def _respond(self, code: int, body: bytes = b"", kind: str = "text/plain") -> None:
        self.close_connection = True
        self.send_response_only(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("Content-Security-Policy", _POLICY)
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self._respond(code)

    def do_GET(self) -> None:
        server = cast(Dashboard, self.server)
        if (self.headers.get_all("Host") != [server.authority]
                or self.headers.get_all("Origin") not in (None, ["http://" + server.authority])
                or self.headers.get_all("Sec-Fetch-Site") not in (None, ["same-origin"], ["none"])):
            self._respond(403)
            return
        if self.path in server.assets:
            self._respond(200, *server.assets[self.path])
            return
        if self.path != "/v1/activity":
            self._respond(404)
            return
        keys = self.headers.get_all("X-VM-View", [])
        if len(keys) != 1 or not keys[0].isascii() or not secrets.compare_digest(keys[0], server.view_key):
            self._respond(403)
            return
        self._respond(200, server.sample(), "application/json")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0, help="loopback port (default chooses a free port)")
    args = parser.parse_args()
    if args.port and not 1024 <= args.port <= 65535:
        parser.error("choose 0 or a port from 1024 to 65535")
    try:
        with Dashboard(args.port) as server:
            print("Open this private link locally. Keep it out of shared logs and messages.")
            print(server.link, flush=True)
            print("Press Ctrl+C to stop the viewer.", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except OSError:
        print("Cannot start the local VM viewer. Check the port and dashboard assets.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
