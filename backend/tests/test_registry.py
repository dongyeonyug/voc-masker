"""A2: 레지스트리 안정화 (로드 락, 실패 캐시, requires, 결정적 선택, 사전 검사).

Run: .venv/bin/python -m tests.test_registry
"""
from __future__ import annotations

import io
import json
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import config
from app.engines import registry as reg
from app.engines.regex_only import Engine as DummyEngine
from app.engines.registry import E_ENGINE_LOAD, EngineLoadError, Registry
from app.jobs import errors
from app.jobs.runner import JobRunner
from app.store import models

REPO_MODELS = Path(__file__).resolve().parents[2] / "models"

STUB_ADAPTER = '''
from app.engines.regex_only import Engine as _Base


class Engine(_Base):
    def __init__(self, model_dir, params):
        super().__init__()
'''


def _engine_dir(models_dir: Path, folder: str, *, name: str | None = None, priority=None,
                requires=None, adapter_py: bool = True) -> Path:
    d = models_dir / folder
    d.mkdir(parents=True, exist_ok=True)
    meta = {"name": name or folder, "version": "1", "adapter": "custom", "types": ["name", "phone"]}
    if priority is not None:
        meta["priority"] = priority
    if requires is not None:
        meta["requires"] = requires
    (d / "engine.json").write_text(json.dumps(meta), encoding="utf-8")
    if adapter_py:
        (d / "adapter.py").write_text(STUB_ADAPTER, encoding="utf-8")
    return d


def _make_paths(root: Path, models_dir: Path) -> config.Paths:
    paths = config.Paths()
    paths.data = root / "data"
    paths.uploads = paths.data / "uploads"
    paths.work = paths.data / "work"
    paths.outputs = paths.data / "outputs"
    paths.app_db = paths.data / "app.db"
    paths.models = models_dir
    paths.ensure()
    return paths


def _xlsx_bytes() -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "접수"
    ws.append(["번호", "내용"])
    for i in range(5):
        ws.append([i, f"연락처 010-1234-56{i:02d} 로 회신 바랍니다"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


class RegistryUnitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="voc_reg_", ignore_cleanup_errors=True)
        self.models = Path(self.temp.name) / "models"
        self.models.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def test_scan_does_not_import_torch(self):
        self.assertNotIn("torch", sys.modules)
        _engine_dir(self.models, "office-bert", priority=100, requires=["adapter.py"])
        Registry(self.models).scan()
        Registry(REPO_MODELS).scan()
        self.assertNotIn("torch", sys.modules)

    def test_concurrent_load_builds_once(self):
        _engine_dir(self.models, "office-bert", priority=100)
        r = Registry(self.models)
        r.scan()
        entry = r.get(None)
        calls = []
        barrier = threading.Barrier(2)

        def slow_build(e):
            calls.append(e.name)
            time.sleep(0.2)
            return DummyEngine()

        got = []
        with mock.patch.object(reg, "_build", slow_build):
            def worker():
                barrier.wait()
                got.append(entry.load())

            threads = [threading.Thread(target=worker) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
        self.assertEqual(calls, ["office-bert"])
        self.assertEqual(len(got), 2)
        self.assertIs(got[0], got[1])
        self.assertTrue(entry.loaded)
        self.assertIsInstance(entry.load_ms, int)

    def test_load_failure_cached_until_reload(self):
        folder = _engine_dir(self.models, "office-bert", priority=100)
        r = Registry(self.models)
        r.scan()
        entry = r.get(None)
        calls = []

        def broken(e):
            calls.append(1)
            raise FileNotFoundError(f"가중치 없음: {folder.resolve()}/ner/model.pt, /Users/someone/x/y.bin")

        with mock.patch.object(reg, "_build", broken):
            with self.assertRaises(EngineLoadError) as first:
                entry.load()
            self.assertEqual(str(first.exception), E_ENGINE_LOAD)
            self.assertTrue(entry.load_error.startswith(f"{E_ENGINE_LOAD}: FileNotFoundError"), entry.load_error)
            self.assertNotIn(str(folder.resolve()), entry.load_error)
            self.assertNotIn("/Users/someone", entry.load_error)
            self.assertIn("model.pt", entry.load_error)
            with self.assertRaises(EngineLoadError):
                entry.load()
            self.assertEqual(len(calls), 1)  # 두 번째 호출은 _build 를 부르지 않는다
            # load_error 와 무관하게 같은 엔트리를 고른다 (B1)
            self.assertIs(r.get(None), entry)

        entry.reload()
        self.assertIsNone(entry.load_error)
        with mock.patch.object(reg, "_build", lambda e: DummyEngine()):
            self.assertIsInstance(entry.load(), DummyEngine)

    def test_requires_missing_selects_dummy(self):
        _engine_dir(self.models, "office-bert", priority=100,
                    requires=["adapter.py", "vendor/engine.py", "ner/model.pt"])
        r = Registry(self.models)
        r.scan()
        entry = r.entries["office-bert"]
        self.assertFalse(entry.ok)
        self.assertEqual(entry.error, "필수 파일 없음: vendor/engine.py")
        self.assertEqual(r.get(None).name, DummyEngine.name)

        (self.models / "office-bert" / "vendor").mkdir()
        (self.models / "office-bert" / "vendor" / "engine.py").write_text("")
        (self.models / "office-bert" / "ner").mkdir()
        (self.models / "office-bert" / "ner" / "model.pt").write_bytes(b"x")
        r.scan()
        self.assertTrue(r.entries["office-bert"].ok)
        self.assertEqual(r.get(None).name, "office-bert")

    def test_requires_outside_folder_rejected(self):
        _engine_dir(self.models, "evil", requires=["../outside.txt"])
        (self.models / "outside.txt").write_text("x")
        r = Registry(self.models)
        r.scan()
        self.assertIn("requires", r.entries["evil"].error)
        self.assertEqual(r.get(None).name, DummyEngine.name)

    def test_priority_then_name(self):
        _engine_dir(self.models, "c-eng", priority=1)
        _engine_dir(self.models, "b-eng", priority=5)
        _engine_dir(self.models, "a-eng", priority=5)
        _engine_dir(self.models, "0-broken", priority=99, adapter_py=False)
        r = Registry(self.models)
        r.scan()
        self.assertFalse(r.entries["0-broken"].ok)
        self.assertEqual(r.get(None).name, "a-eng")
        self.assertEqual(r.get("c-eng").name, "c-eng")
        _engine_dir(self.models, "z-eng", priority=6)
        r.scan()
        self.assertEqual(r.get(None).name, "z-eng")

    def test_runtime_load_failure_fails_job_with_code(self):
        _engine_dir(self.models, "office-bert", priority=100)
        paths = _make_paths(Path(self.temp.name), self.models)
        session = models.make_session_factory(paths.app_db_url)
        r = Registry(self.models)
        r.scan()
        upload = paths.uploads / "a.xlsx"
        upload.write_bytes(_xlsx_bytes())

        def broken(e):
            raise RuntimeError("model load exploded")

        with mock.patch.object(reg, "_build", broken):
            runner = JobRunner(paths, session, lambda name: r.get(name).load())
            state = runner.create([(upload, "a.xlsx")])
            deadline = time.monotonic() + 15
            while state.status not in ("failed", "done", "cancelled") and time.monotonic() < deadline:
                time.sleep(0.05)
        self.assertEqual(state.status, "failed")
        self.assertEqual(state.error, errors.message(E_ENGINE_LOAD))
        with session() as s:
            job = s.get(models.Job, state.id)
            self.assertEqual(job.status, "failed")
            self.assertEqual(job.error, E_ENGINE_LOAD)


class HttpTests(unittest.TestCase):
    def start(self, models_dir: Path):
        import uvicorn
        from app.main import create_app

        self.paths = _make_paths(Path(self.temp.name), models_dir)
        previous = config.PATHS
        config.PATHS = self.paths
        try:
            self.app = create_app()
        finally:
            config.PATHS = previous
        self.assertNotIn("torch", sys.modules)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        self.server = uvicorn.Server(uvicorn.Config(self.app, log_level="critical", access_log=False, lifespan="off"))
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [sock]}, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(self.server.started)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="voc_reg_http_", ignore_cleanup_errors=True)
        self.models = Path(self.temp.name) / "models"
        self.models.mkdir()
        self.server = None

    def tearDown(self):
        if self.server:
            self.server.should_exit = True
            self.thread.join(timeout=10)
        self.temp.cleanup()

    def request(self, method: str, path: str, body: bytes | None = None, headers=None) -> tuple[int, dict]:
        req = urllib.request.Request(self.base + path, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode()
            exc.close()
            return exc.code, json.loads(raw)

    def post_job(self) -> tuple[int, dict]:
        boundary = uuid.uuid4().hex
        body = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"files\"; filename=\"a.xlsx\"\r\n"
            f"Content-Type: application/octet-stream\r\n\r\n"
        ).encode() + _xlsx_bytes() + f"\r\n--{boundary}--\r\n".encode()
        return self.request("POST", "/api/jobs", body, {"Content-Type": f"multipart/form-data; boundary={boundary}"})

    def job_rows(self) -> int:
        with self.app.state.session_factory() as s:
            return s.query(models.Job).count()

    def test_b1_build_failure_returns_409_without_job(self):
        _engine_dir(self.models, "office-bert", priority=100, requires=["adapter.py"])
        self.start(self.models)
        registry = self.app.state.registry

        def broken(e):
            raise RuntimeError("weights missing")

        with mock.patch.object(reg, "_build", broken):
            with self.assertRaises(EngineLoadError):
                registry.get(None).load()  # 시작 시 warmup 이 실패한 상황
        self.assertEqual(registry.get(None).name, "office-bert")

        code, health = self.request("GET", "/api/health")
        self.assertEqual(code, 200)
        self.assertEqual(health["engine"]["name"], "office-bert")
        self.assertFalse(health["engine"]["loaded"])
        self.assertTrue(health["engine"]["error"].startswith(E_ENGINE_LOAD))

        code, body = self.post_job()
        self.assertEqual(code, 409, body)
        self.assertEqual(body["detail"]["code"], E_ENGINE_LOAD)
        self.assertEqual(body["detail"]["message"], f"모델을 불러오지 못했습니다({E_ENGINE_LOAD})")
        self.assertNotIn("warning", body)
        self.assertEqual(self.job_rows(), 0)
        self.assertEqual(list(self.paths.work.glob("*.db")), [])
        self.assertEqual(list(self.paths.uploads.iterdir()), [])
        self.assertEqual(self.app.state.runner.jobs, {})

    def test_dummy_selected_adds_warning(self):
        _engine_dir(self.models, "office-bert", priority=100, requires=["vendor/engine.py"])
        self.start(self.models)
        code, health = self.request("GET", "/api/health")
        self.assertEqual(health["engine"], {"name": DummyEngine.name, "loaded": False, "load_ms": None, "error": None})

        code, body = self.post_job()
        self.assertEqual(code, 200, body)
        self.assertIn("더미", body["warning"])
        job_id = body["job"]["id"]
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            _, snap = self.request("GET", f"/api/jobs/{job_id}")
            if snap["status"] in ("done", "failed", "cancelled"):
                break
            time.sleep(0.1)
        self.assertEqual(snap["status"], "done", snap)
        _, health = self.request("GET", "/api/health")
        self.assertTrue(health["engine"]["loaded"])

    def test_ok_engine_no_warning(self):
        _engine_dir(self.models, "office-bert", priority=100, requires=["adapter.py"])
        self.start(self.models)
        code, body = self.post_job()
        self.assertEqual(code, 200, body)
        self.assertNotIn("warning", body)
        job_id = body["job"]["id"]
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            _, snap = self.request("GET", f"/api/jobs/{job_id}")
            if snap["status"] in ("done", "failed", "cancelled"):
                break
            time.sleep(0.1)
        self.assertEqual(snap["status"], "done", snap)
        self.assertEqual(snap["engine"], "office-bert")


if __name__ == "__main__":
    unittest.main(verbosity=2)
