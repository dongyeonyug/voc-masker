"""S0: 작업 번호 검증과 경로 탈출 방지.

Run: .venv/bin/python -m tests.test_ids
"""
from __future__ import annotations

import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import config
from app.engines.regex_only import Engine
from app.jobs import retention
from app.jobs.ids import JOB_ID_RE, inside, validate_job_id
from app.jobs.review import ReviewService
from app.jobs.runner import JobRunner
from app.store import models

GOOD = "20261202_101010_abcd"


def _make_paths(root: Path) -> config.Paths:
    paths = config.Paths()
    paths.data = root / "data"
    paths.uploads = paths.data / "uploads"
    paths.work = paths.data / "work"
    paths.outputs = paths.data / "outputs"
    paths.app_db = paths.data / "app.db"
    paths.models = root / "empty_models"
    paths.ensure()
    return paths


def _seed(paths: config.Paths) -> list[Path]:
    """지워지면 안 되는 파일들."""
    files = [
        paths.data / "sentinel.txt",
        paths.work / "sentinel.txt",
        paths.uploads / "sentinel.txt",
        paths.outputs / "sentinel.txt",
    ]
    for f in files:
        f.write_text("keep", encoding="utf-8")
    return files


class JobIdFormatTests(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(validate_job_id(GOOD), GOOD)
        self.assertTrue(JOB_ID_RE.match(GOOD))

    def test_boundaries_rejected(self):
        bad = [
            "..", ".", "", "...",
            "20261202_101010_ABCD",        # 대문자
            "20261202_101010_abcd0",       # 길이 초과
            "20261202_101010_abc",         # 길이 부족
            GOOD + "\n",                   # 끝 줄바꿈
            GOOD + "\x00",                 # NUL
            "20261202_101010_ab\x00d",
            "2026120_101010_abcd",
            "20261202-101010_abcd",
            "20261202_101010_abcg",        # 16진수 아님
            "２0261202_101010_abcd",        # 전각 숫자
            "../20261202_101010_abcd",
            "20261202_101010_abcd/..",
            None, 20261202,
        ]
        for value in bad:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    validate_job_id(value)

    def test_inside(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            base = Path(tmp)
            self.assertEqual(inside(base, "a.db"), base.resolve() / "a.db")
            for parts in (("..",), (".",), ("a", "b"), ("../x",), ("/etc/passwd",)):
                with self.subTest(parts=parts):
                    with self.assertRaises(ValueError):
                        inside(base, *parts)


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="voc_ids_", ignore_cleanup_errors=True)
        self.paths = _make_paths(Path(self.temp.name))
        self.session = models.make_session_factory(self.paths.app_db_url)
        self.keep = _seed(self.paths)

    def tearDown(self):
        self.temp.cleanup()

    def assertIntact(self):
        for d in (self.paths.data, self.paths.work, self.paths.uploads, self.paths.outputs):
            self.assertTrue(d.is_dir(), d)
        for f in self.keep:
            self.assertTrue(f.is_file(), f)

    def test_purge_dotdot_raises(self):
        for bad in ("..", ".", "", "../outputs", GOOD.upper()):
            with self.subTest(job_id=bad):
                with self.assertRaises(ValueError):
                    retention.purge(self.paths, self.session, bad)
                self.assertIntact()

    def test_malformed_names_ignored(self):
        (self.paths.work / "...db").write_text("x")
        (self.paths.work / "evil.db").write_text("x")
        (self.paths.outputs / "evil").mkdir()
        (self.paths.outputs / "evil" / "f.txt").write_text("x")
        (self.paths.work / f"{GOOD}.db").write_text("x")
        (self.paths.outputs / GOOD).mkdir()
        ids = [r.job_id for r in retention.list_retained(self.paths)]
        self.assertEqual(ids, [GOOD])
        got = retention.purge_all(self.paths, self.session)
        self.assertEqual(got["jobs"], [GOOD])
        self.assertTrue((self.paths.work / "evil.db").is_file())
        self.assertTrue((self.paths.outputs / "evil" / "f.txt").is_file())
        self.assertFalse((self.paths.work / f"{GOOD}.db").exists())
        self.assertIntact()

    def test_runner_and_review_validate(self):
        runner = JobRunner(self.paths, self.session, lambda _: Engine())
        review = ReviewService(self.paths, runner)
        self.assertIsNone(runner.get(GOOD))
        self.assertEqual(review.db_path(GOOD), self.paths.work.resolve() / f"{GOOD}.db")
        for bad in ("..", "x"):
            with self.assertRaises(ValueError):
                runner.get(bad)
            with self.assertRaises(ValueError):
                review.db_path(bad)


class HttpTests(unittest.TestCase):
    def setUp(self):
        import uvicorn
        from app.main import create_app

        self.temp = tempfile.TemporaryDirectory(prefix="voc_ids_http_", ignore_cleanup_errors=True)
        self.paths = _make_paths(Path(self.temp.name))
        self.keep = _seed(self.paths)
        previous = config.PATHS
        config.PATHS = self.paths
        try:
            app = create_app()
        finally:
            config.PATHS = previous
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        self.server = uvicorn.Server(uvicorn.Config(app, log_level="critical", access_log=False, lifespan="off"))
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [sock]}, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(self.server.started)

    def tearDown(self):
        self.server.should_exit = True
        self.thread.join(timeout=10)
        self.temp.cleanup()

    def status(self, method: str, path: str) -> tuple[int, str]:
        req = urllib.request.Request(self.base + path, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as exc:
            body = exc.read().decode()
            exc.close()
            return exc.code, body

    def assertIntact(self):
        for d in (self.paths.data, self.paths.work, self.paths.uploads, self.paths.outputs):
            self.assertTrue(d.is_dir(), d)
        for f in self.keep:
            self.assertTrue(f.is_file(), f)

    def test_delete_traversal_rejected(self):
        for path in ("/api/jobs/%2E%2E/data", "/api/jobs/..%2E/data", "/api/jobs/%2e/data",
                     "/api/jobs/20261202_101010_ABCD/data"):
            with self.subTest(path=path):
                code, body = self.status("DELETE", path)
                self.assertEqual(code, 400, body)
                self.assertIn("잘못된 작업 번호", body)
                self.assertIntact()

    def test_other_job_routes_rejected(self):
        for method, path in (("GET", "/api/jobs/%2E%2E"), ("POST", "/api/jobs/%2E%2E/cancel"),
                             ("GET", "/api/jobs/%2E%2E/review/grid"), ("GET", "/api/jobs/bad/download")):
            with self.subTest(path=path):
                code, body = self.status(method, path)
                self.assertEqual(code, 400, body)
        self.assertIntact()

    def test_valid_id_still_routed(self):
        code, _ = self.status("GET", f"/api/jobs/{GOOD}")
        self.assertEqual(code, 404)
        code, _ = self.status("DELETE", f"/api/jobs/{GOOD}/data")
        self.assertEqual(code, 200)
        code, _ = self.status("DELETE", "/api/data")
        self.assertEqual(code, 200)
        self.assertIntact()


if __name__ == "__main__":
    unittest.main(verbosity=2)
