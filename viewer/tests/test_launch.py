"""Start-up port checks (viewer/launch.py) against small fake servers."""

import json
import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from viewer import launch


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def fake_server():
    servers = []

    def start(body):
        class H(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                data = json.dumps(body).encode() if body is not None else b"<html>not a viewer</html>"
                self.send_response(200 if self.path == "/api/config" and body is not None else 404)
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", _free_port()), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        return srv.server_address[1]

    yield start
    for s in servers:
        s.shutdown()
        s.server_close()


def test_fingerprint_is_stable_and_reported(client):
    fp = launch.code_fingerprint()
    assert len(fp) == 12 and fp == launch.code_fingerprint()
    assert client.get("/api/config").json()["build"] == fp


def test_free_port_starts():
    assert launch.resolve_port_conflict("127.0.0.1", _free_port(), replace=False, open_url=None) is None


def test_other_program_on_the_port(fake_server, capsys):
    port = fake_server(None)
    assert launch.resolve_port_conflict("127.0.0.1", port, replace=False, open_url=None) == 1
    assert "not a NetCDF viewer" in capsys.readouterr().out


def test_same_version_is_opened_not_restarted(fake_server):
    port = fake_server({"roots": [], "version": "0.1.0", "build": launch.code_fingerprint()})
    opened = []
    assert launch.resolve_port_conflict("127.0.0.1", port, replace=False, open_url=opened.append) == 0
    assert opened == [f"http://127.0.0.1:{port}/"]


def test_older_viewer_without_a_console_is_left_alone(fake_server, capsys, monkeypatch):
    port = fake_server({"roots": [], "version": "0.1.0"})  # predates the build field
    monkeypatch.setattr(launch.sys, "stdin", None)
    stopped = []
    monkeypatch.setattr(launch, "stop_viewer", stopped.append)
    assert launch.resolve_port_conflict("127.0.0.1", port, replace=False, open_url=None) == 1
    assert stopped == [] and "different version" in capsys.readouterr().out


def test_process_root_climbs_launchers_only():
    me = os.getpid()
    procs = [
        {"ProcessId": 1, "ParentProcessId": 0, "Name": "explorer.exe", "CommandLine": "explorer"},
        {"ProcessId": 10, "ParentProcessId": 1, "Name": "cmd.exe", "CommandLine": 'cmd /c ""C:\\nc-viewer\\run_viewer.bat" "'},
        {"ProcessId": 11, "ParentProcessId": 10, "Name": "python.exe", "CommandLine": '".venv\\Scripts\\python.exe" -m viewer'},
        {"ProcessId": 12, "ParentProcessId": 11, "Name": "python.exe", "CommandLine": '".venv\\Scripts\\python.exe" -m viewer'},
        {"ProcessId": 20, "ParentProcessId": 1, "Name": "pwsh.exe", "CommandLine": "pwsh"},
        {"ProcessId": 21, "ParentProcessId": 20, "Name": "python.exe", "CommandLine": "python -m viewer --port 9000"},
        {"ProcessId": me, "ParentProcessId": 20, "Name": "python.exe", "CommandLine": "python -m viewer"},
    ]
    assert launch.viewer_process_root(12, procs) == 10      # the shortcut's window goes too
    assert launch.viewer_process_root(21, procs) == 21      # a terminal is never closed
    # never climb into this process's own ancestry
    procs2 = [p for p in procs if p["ProcessId"] != me] + [{"ProcessId": me, "ParentProcessId": 10, "Name": "python.exe", "CommandLine": "x"}]
    assert launch.viewer_process_root(12, procs2) == 11
