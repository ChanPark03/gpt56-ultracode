from __future__ import annotations

import json
import http.client
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_dashboard_api_mount_is_session_authenticated(tmp_path) -> None:
    home = tmp_path / ".hermes"
    plugin = home / "plugins" / "gpt56-ultracode-runtime"
    shutil.copytree(
        ROOT,
        plugin,
        ignore=shutil.ignore_patterns(".git", ".pytest_cache", "__pycache__", "*.pyc"),
    )
    home.mkdir(exist_ok=True)
    (home / "config.yaml").write_text(
        "plugins:\n  enabled:\n    - gpt56-ultracode-runtime\n"
    )
    token = "dashboard-test-token"
    port_file = tmp_path / "dashboard.port"
    code = """
import os
import socket
from pathlib import Path

import uvicorn
from hermes_cli import web_server

sock = socket.socket()
sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
sock.bind(('127.0.0.1', 0))
sock.listen(128)
Path(os.environ['PORT_FILE']).write_text(str(sock.getsockname()[1]))
server = uvicorn.Server(uvicorn.Config(
    web_server.app,
    host='127.0.0.1',
    port=0,
    log_level='critical',
    access_log=False,
))
server.run(sockets=[sock])
"""
    environment = {
        **os.environ,
        "HOME": str(tmp_path),
        "HERMES_HOME": str(home),
        "HERMES_DASHBOARD_SESSION_TOKEN": token,
        "PORT_FILE": str(port_file),
    }
    process = subprocess.Popen(
        [sys.executable, "-c", code],
        env=environment,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while not port_file.exists():
            assert process.poll() is None, f"dashboard exited with {process.returncode}"
            assert time.monotonic() < deadline, "dashboard did not bind a loopback listener"
            time.sleep(0.05)
        port = int(port_file.read_text())

        def status(path: str, *, session_token: str | None = None, body: dict | None = None) -> int:
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            payload = json.dumps(body).encode() if body is not None else None
            headers = {"Content-Type": "application/json"} if payload is not None else {}
            if session_token is not None:
                headers["X-Hermes-Session-Token"] = session_token
            connection.request("POST" if payload is not None else "GET", path, payload, headers)
            response = connection.getresponse()
            response.read()
            connection.close()
            return response.status

        base = "/api/plugins/gpt56-ultracode-runtime"
        while True:
            try:
                assert status(base + "/health", session_token=token) == 200
                break
            except (ConnectionError, OSError):
                assert process.poll() is None, f"dashboard exited with {process.returncode}"
                assert time.monotonic() < deadline, "dashboard listener did not become ready"
                time.sleep(0.05)
        assert status(base + "/health") == 401
        control = base + "/workflows/t_missing/control"
        assert status(control, body={"action": "invalid"}) == 401
        assert status(control, session_token=token, body={"action": "invalid"}) == 400
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
