"""'프로그램 종료' 버튼(POST /api/shutdown)과 중복 실행 방지.

Run: .venv/bin/python -m tests.test_shutdown
"""
from __future__ import annotations

import json
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import config
from app.main import create_app, running_instance
from tests.test_restart import _make_paths


class ShutdownTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="voc-shutdown-", ignore_cleanup_errors=True)
        paths = _make_paths(Path(self.temp.name))
        previous = config.PATHS
        config.PATHS = paths
        try:
            self.app = create_app()
        finally:
            config.PATHS = previous
        self.exited = threading.Event()
        self.app.state.request_exit = self.exited.set

        import uvicorn
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(self.app, log_level="critical", access_log=False, lifespan="off"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(server.started)
        self.addCleanup(lambda: (setattr(server, "should_exit", True), thread.join(5)))
        self.addCleanup(lambda: self.app.state.session_factory.kw["bind"].dispose())
        self.addCleanup(self.temp.cleanup)

    def post(self, path="/api/shutdown", headers=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method="POST", data=b"")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"null")

    OK = {"X-VOC-Action": "shutdown"}

    def test_requires_custom_header(self):
        status, _ = self.post()
        self.assertEqual(status, 403)
        status, _ = self.post(headers={"X-VOC-Action": "other"})
        self.assertEqual(status, 403)
        self.assertFalse(self.exited.wait(1.5), "머리글이 없으면 꺼지면 안 된다")

    def test_rejects_foreign_host_and_origin(self):
        status, _ = self.post(headers={**self.OK, "Host": "evil.example.com"})
        self.assertEqual(status, 403)
        status, _ = self.post(headers={**self.OK, "Origin": "https://evil.example.com"})
        self.assertEqual(status, 403)
        self.assertFalse(self.exited.wait(1.5))

    def test_local_origin_is_accepted(self):
        status, body = self.post(headers={**self.OK, "Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual((status, body["stopping"], body["cancelled_jobs"]), (200, True, 0))
        self.assertTrue(self.exited.wait(3), "서버를 끄는 함수가 불려야 한다")

    def test_localhost_name_is_accepted(self):
        status, _ = self.post(headers={**self.OK, "Host": f"localhost:{self.port}"})
        self.assertEqual(status, 200)
        self.assertTrue(self.exited.wait(3))

    def test_running_job_needs_force(self):
        runner = self.app.state.runner
        runner.jobs["20260101_000000_abcd"] = types.SimpleNamespace(status="running")
        with mock.patch.object(runner, "cancel", return_value=True) as cancel:
            status, body = self.post(headers=self.OK)
            self.assertEqual(status, 409)
            self.assertEqual(body["detail"]["code"], "E_JOBS_RUNNING")
            self.assertEqual(body["detail"]["active_jobs"], 1)
            self.assertFalse(self.exited.wait(1.5), "처리 중이면 force 없이 꺼지면 안 된다")
            cancel.assert_not_called()

            status, body = self.post("/api/shutdown?force=true", headers=self.OK)
            self.assertEqual((status, body["cancelled_jobs"]), (200, 1))
            cancel.assert_called_once_with("20260101_000000_abcd")
            self.assertTrue(self.exited.wait(3))

    def test_finished_job_does_not_block(self):
        self.app.state.runner.jobs["20260101_000000_beef"] = types.SimpleNamespace(status="done")
        status, _ = self.post(headers=self.OK)
        self.assertEqual(status, 200)
        self.assertTrue(self.exited.wait(3))

    def test_running_instance_detection(self):
        self.assertTrue(running_instance(self.port))
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            free = s.getsockname()[1]
        self.assertFalse(running_instance(free, timeout=.5))

    def test_running_instance_ignores_other_servers(self):
        import http.server

        class Other(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = b'{"app": "something else"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        httpd = http.server.HTTPServer(("127.0.0.1", 0), Other)
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close()))
        self.assertFalse(running_instance(httpd.server_address[1], timeout=2))


if __name__ == "__main__":
    unittest.main()
