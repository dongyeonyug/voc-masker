"""S4 비식별화 + 로그 테스트.

실행: cd backend && .venv/bin/python -m tests.test_deidentify

원래 파일명(한글·공백·NFC/NFD)이 app.db, app.db-wal, app.db.bak-*, logs/*.log*, self-test.json
과 uploads 저장 이름에 남지 않는지 raw bytes 로 확인한다. 처리·실패 주입·삭제·0.8.0 마이그레이션을
모두 거친 뒤에 검사한다.
"""
from __future__ import annotations

import io
import json
import logging
import os
import re
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unicodedata
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openpyxl import Workbook  # noqa: E402

from app import config, logging_setup  # noqa: E402
from app.api.routes import _attachment  # noqa: E402
from app.core import excel_io  # noqa: E402
from app.engines import regex_only  # noqa: E402
from app.jobs import errors  # noqa: E402
from app.store import migrations, models  # noqa: E402
from app.store.migrations import Step  # noqa: E402
from tests.fixtures import make_v080  # noqa: E402

NAME = "홍길동_민원_010-1234-5678.xlsx"
SPACED = "홍 길동 민원 (2).xlsx"
NFD_NAME = unicodedata.normalize("NFD", "홍길동_민원_NFD변형.xlsx")
NAMES = [NAME, SPACED, NFD_NAME]
TRACEBACK = b"Traceback (most recent call last)"


def needles() -> list[bytes]:
    out: set[bytes] = set()
    for name in NAMES + [make_v080.ORIGINAL_NAME, make_v080.OUT_NAME]:
        for form in ("NFC", "NFD"):
            n = unicodedata.normalize(form, name)
            out.add(n.encode("utf-8"))
            out.add(Path(n).stem.encode("utf-8"))
    for form in ("NFC", "NFD"):
        out.add(unicodedata.normalize(form, "홍길동").encode("utf-8"))
    return sorted(out)


def xlsx_bytes(rows: int = 4) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "접수"
    ws.append(["APLCNT_NM", "TELNO", "QSTN_CN", "PRCS_STTS"])
    for i in range(rows):
        ws.append([f"김가{chr(0xac00 + i)}", f"010-1234-{i:04d}",
                   f"합성 문의 {i}번입니다. 홍길동 님께 010-1234-{i:04d} 로 연락 주세요.", "접수"])
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


def make_paths(root: Path) -> config.Paths:
    paths = config.Paths()
    paths.data = root / "data"
    paths.uploads = paths.data / "uploads"
    paths.work = paths.data / "work"
    paths.outputs = paths.data / "outputs"
    paths.app_db = paths.data / "app.db"
    paths.models = root / "empty_models"
    paths.logs = None
    return paths


def seed_v080(path: Path) -> None:
    """0.8.0 app.db 에 시험 파일명을 담은 행을 더한다(마이그레이션 입력)."""
    make_v080.make_app_db(path)
    conn = sqlite3.connect(path)
    try:
        for i, name in enumerate(NAMES, start=1):
            conn.execute(
                "INSERT INTO job_file (job_id, idx, filename, sheet, rows, status, error, out_name)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (make_v080.DONE_JOB, i, name, "Sheet1", 3, "skipped",
                 f"저장 실패: /tmp/x/{name}", f"{i}_{Path(name).stem}_마스킹_r0.xlsx"),
            )
        conn.execute("UPDATE job SET error = ? WHERE id = ?",
                     (f"[Errno 13] Permission denied: '/data/uploads/abc_0_{NAME}'", make_v080.PURGED_JOB))
        conn.commit()
    finally:
        conn.close()


def user_version(path: Path) -> int:
    conn = sqlite3.connect(path)
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="voc-deid-", ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.paths = make_paths(self.root)
        self.paths.data.mkdir(parents=True)

    def tearDown(self):
        app = getattr(self, "app", None)
        if app is not None:
            try:
                app.state.session_factory.kw["bind"].dispose()
            except Exception:
                pass
        logging_setup.configure(self.paths, None)  # 파일 핸들러를 닫는다
        self.temp.cleanup()

    def create_app(self):
        from app.main import create_app
        previous = config.PATHS
        config.PATHS = self.paths
        try:
            self.app = create_app()
        finally:
            config.PATHS = previous
        return self.app

    def log_files(self) -> list[Path]:
        logs = self.paths.data / "logs"
        return sorted(logs.glob("*.log*")) if logs.is_dir() else []

    def flush_logs(self):
        for h in logging.getLogger().handlers:
            h.flush()


class HttpFlowTests(Base):
    def serve(self, app):
        import uvicorn
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="critical", access_log=False,
                                               lifespan="off", log_config=None))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(server.started)
        self.addCleanup(lambda: (setattr(server, "should_exit", True), thread.join(5)))
        self.base = f"http://127.0.0.1:{port}"

    def request(self, method, path, body=None, headers=None, raw=False):
        req = urllib.request.Request(self.base + path, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
                return resp.status, (data, dict(resp.headers)) if raw else json.loads(data or b"null")
        except urllib.error.HTTPError as exc:
            data = exc.read()
            exc.close()
            return exc.code, json.loads(data or b"null")

    def multipart(self, fields: dict[str, str], files: list[tuple[str, bytes]]):
        boundary = uuid.uuid4().hex
        parts = []
        for k, v in fields.items():
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
        for name, data in files:
            parts.append(
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"files\"; filename=\"{name}\"\r\n"
                f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8") + data + b"\r\n"
            )
        parts.append(f"--{boundary}--\r\n".encode())
        return b"".join(parts), {"Content-Type": f"multipart/form-data; boundary={boundary}"}

    def plan(self, names):
        body, headers = self.multipart({}, [(n, xlsx_bytes()) for n in names])
        code, plan = self.request("POST", "/api/plans", body, headers)
        self.assertEqual(code, 200, plan)
        self.assertEqual([f["name"] for f in plan["files"]], names, "원래 이름은 PlanStore 에 그대로 있다")
        return plan

    def test_too_many_files_are_refused(self):
        from app.api import routes

        self.serve(self.create_app())
        names = [f"f{i}.xlsx" for i in range(routes.MAX_FILES + 1)]
        body, headers = self.multipart({}, [(n, xlsx_bytes()) for n in names])
        code, got = self.request("POST", "/api/plans", body, headers)
        self.assertEqual(code, 400, got)
        self.assertIn(f"{routes.MAX_FILES}개까지", got["detail"])
        # 상한 개수는 받아들인다
        self.plan(names[:routes.MAX_FILES])

    def run_job(self, plan):
        body, headers = self.multipart({"plan_id": plan["plan_id"], "column_actions": "[]"}, [])
        code, got = self.request("POST", "/api/jobs", body, headers)
        self.assertEqual(code, 200, got)
        job_id = got["job"]["id"]
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            code, snap = self.request("GET", f"/api/jobs/{job_id}")
            if snap["status"] not in ("queued", "running"):
                return snap
            time.sleep(.05)
        self.fail("작업이 끝나지 않았습니다")

    def test_full_flow_leaves_no_original_names(self):
        seed_v080(self.paths.app_db)
        app = self.create_app()
        self.assertEqual(app.state.startup_problems, [])
        self.assertEqual(user_version(self.paths.app_db), migrations.APP_LATEST)
        self.serve(app)

        # 1) 정상 처리 — 세 이름(NFC, 공백, NFD)
        plan = self.plan(NAMES)
        upload_names = sorted(p.name for p in self.paths.uploads.iterdir())
        self.assertEqual(len(upload_names), 3)
        for n in upload_names:
            self.assertRegex(n, r"^[0-9a-f]{32}_\d+\.xlsx$")
        snap = self.run_job(plan)
        self.assertEqual(snap["status"], "done", snap)
        job_ok = snap["id"]
        # 화면에는 원래 이름이 보인다(메모리·작업 DB)
        self.assertEqual([f["name"] for f in snap["files"]], NAMES)

        # 다운로드 파일명은 지금과 같다: {idx}_{원래 stem}_마스킹_r{n}.xlsx
        review = app.state.review
        for row in review.list_rows(job_ok, limit=500):
            for cell in row["cells"]:
                d = review.detail(job_ok, cell["id"])
                if d["review_required"] and not d["blocked"]:
                    review.acknowledge(job_ok, cell["id"], d["revision"])
        code, body = self.request("POST", f"/api/jobs/{job_ok}/validate")
        self.assertEqual(code, 200, body)
        for f in snap["files"]:
            expected = f"{f['idx']}_{Path(f['name']).stem}_마스킹_r0.xlsx"
            self.assertEqual(f["out"], expected)
            code, (data, headers) = self.request("GET", f"/api/jobs/{job_ok}/download/file/{f['idx']}", raw=True)
            self.assertEqual(code, 200)
            self.assertEqual(headers["content-disposition"], _attachment(expected))
            self.assertTrue(data.startswith(b"PK"))

        # 2) 실패 주입 — 엔진 실행 실패(E_ENGINE_RUN)
        def broken(_):
            engine = regex_only.Engine()

            def detect(texts):
                raise RuntimeError(f"boom {self.paths.uploads / NAME} {NAME}")
            engine.detect = detect
            return engine
        runner = app.state.runner
        original_getter = runner.get_engine
        runner.get_engine = broken
        try:
            snap = self.run_job(self.plan([NAME]))
        finally:
            runner.get_engine = original_getter
        self.assertEqual(snap["status"], "failed")
        self.assertEqual(snap["error_code"], errors.E_ENGINE_RUN)
        self.assertIn("탐지 엔진 실행에 실패", snap["error"])
        job_run_fail = snap["id"]

        # 3) 실패 주입 — 저장 실패(E_WRITE), 예외 문구에 경로·파일명
        def deny(src, dst, *a, **k):
            raise PermissionError(f"[Errno 13] Permission denied: '{dst}'")
        with mock.patch.object(excel_io, "write_masked", side_effect=deny):
            snap = self.run_job(self.plan([SPACED, NFD_NAME]))
        self.assertEqual(snap["status"], "done")
        self.assertEqual([f["error_code"] for f in snap["files"]], [errors.E_WRITE, errors.E_WRITE])
        self.assertEqual(snap["files"][0]["error"], errors.message(errors.E_WRITE))
        self.assertIn("다른 프로그램에서 열려 있을 수 있습니다", snap["files"][0]["error"])
        job_write_fail = snap["id"]

        # 4) 일부러 낸 예외 — 파일 로그에 traceback·이름이 남지 않는다
        try:
            raise ValueError(f"deliberate {self.paths.uploads / NAME} {SPACED}")
        except ValueError:
            logging.getLogger("app.deidentify_test").exception("의도한 예외: %s", NAME)
        logging.getLogger("uvicorn.error").info("uvicorn info %s", NAME)
        logging.getLogger("transformers").warning("third party %s", NAME)

        # app.db 행은 file#idx 와 코드뿐이다
        with app.state.session_factory() as s:
            rows = s.query(models.JobFile).all()
            self.assertTrue(rows)
            for r in rows:
                self.assertEqual(r.filename, f"file#{r.idx}")
                self.assertIn(r.out_name, (None, f"file#{r.idx}"))
                self.assertIn(r.error, {None, *errors.CODES})
            for j in s.query(models.Job).all():
                self.assertIn(j.error, {None, *errors.CODES})
            self.assertEqual(s.get(models.Job, job_run_fail).error, errors.E_ENGINE_RUN)
            write_rows = s.query(models.JobFile).filter_by(job_id=job_write_fail).all()
            self.assertEqual({r.error for r in write_rows}, {errors.E_WRITE})
            self.assertEqual(s.get(models.Job, make_v080.PURGED_JOB).error, errors.E_LEGACY)

        # 5) 삭제
        for job_id in (job_ok, job_run_fail, job_write_fail):
            code, body = self.request("DELETE", f"/api/jobs/{job_id}/data")
            self.assertEqual(code, 200, body)

        # 파일 로그: 이벤트는 있고 traceback·이름은 없다
        self.flush_logs()
        logs = self.log_files()
        self.assertEqual([p.name for p in logs], ["voc-masker.log"])
        text = b"".join(p.read_bytes() for p in logs)
        self.assertIn(b"event=job_finished", text)
        self.assertIn(b"code=E_ENGINE_RUN", text)
        self.assertIn(b"code=E_WRITE", text)
        self.assertIn(b"event=migration_applied", text)
        self.assertNotIn(TRACEBACK, text)
        self.assertNotIn(b"uvicorn info", text)
        self.assertNotIn(b"third party", text)
        self.assertNotIn(b"deliberate", text)
        for line in text.splitlines():
            self.assertFalse(line.startswith(TRACEBACK), line)

        self.assert_no_names()

    def assert_no_names(self):
        data = self.paths.data
        targets = [data / "app.db"]
        targets += [p for p in (data / "app.db-wal", data / "app.db-journal") if p.exists()]
        targets += sorted(data.glob("app.db.bak-*"))
        targets += self.log_files()
        self_tests = [p for p in self.root.rglob("self-test.json")]
        # 이 코드는 self-test.json 을 쓰지 않는다
        self.assertEqual(self_tests, [])
        self.assertFalse(any(data.glob("app.db.bak-*")), "성공한 마이그레이션은 백업을 지운다")
        for path in targets:
            raw = path.read_bytes()
            for needle in needles():
                self.assertNotIn(needle, raw, f"{path.name} 에 {needle!r}")
        if self.paths.uploads.is_dir():
            for p in self.paths.uploads.iterdir():
                for name in NAMES:
                    for form in ("NFC", "NFD"):
                        self.assertNotIn(Path(unicodedata.normalize(form, name)).stem,
                                         unicodedata.normalize(form, p.name))


class MigrationV3Tests(Base):
    def test_v080_fixture_rewritten_and_vacuumed(self):
        seed_v080(self.paths.app_db)
        sf = models.make_session_factory(self.paths.app_db_url)
        try:
            self.assertEqual(user_version(self.paths.app_db), 3)
            with sf() as s:
                files = s.query(models.JobFile).order_by(models.JobFile.idx).all()
                self.assertEqual([f.filename for f in files], ["file#0", "file#1", "file#2", "file#3"])
                self.assertEqual([f.out_name for f in files], ["file#0", "file#1", "file#2", "file#3"])
                self.assertEqual([f.error for f in files], [None, errors.E_LEGACY, errors.E_LEGACY,
                                                            errors.E_LEGACY])
                self.assertEqual(s.get(models.Job, make_v080.DONE_JOB).error, errors.E_LEGACY)
                self.assertEqual(s.get(models.Job, make_v080.PURGED_JOB).error, errors.E_LEGACY)
            with sf() as s:
                conn = s.connection().connection
                self.assertEqual(conn.execute("PRAGMA secure_delete").fetchone()[0], 1)
        finally:
            sf.kw["bind"].dispose()
        self.assertFalse(any(self.paths.data.glob("app.db.bak-*")))
        raw = self.paths.app_db.read_bytes()
        for needle in needles():
            self.assertNotIn(needle, raw)

    def test_known_codes_and_nulls_preserved(self):
        seed_v080(self.paths.app_db)
        conn = sqlite3.connect(self.paths.app_db)
        conn.execute("UPDATE job SET error = 'E_INTERRUPTED' WHERE id = ?", (make_v080.DONE_JOB,))
        conn.execute("UPDATE job_file SET out_name = NULL WHERE idx = 2")
        conn.commit()
        conn.close()
        sf = models.make_session_factory(self.paths.app_db_url)
        try:
            with sf() as s:
                self.assertEqual(s.get(models.Job, make_v080.DONE_JOB).error, errors.E_INTERRUPTED)
                f2 = s.query(models.JobFile).filter_by(idx=2).one()
                self.assertIsNone(f2.out_name)
        finally:
            sf.kw["bind"].dispose()

    def test_failure_in_v3_keeps_v2_backup_and_reports(self):
        seed_v080(self.paths.app_db)

        def failing(conn):
            migrations._app_v3(conn)
            raise RuntimeError(f"주입한 실패 {NAME}")

        steps = [s if s.version != 3 else Step(3, s.name, failing) for s in migrations.APP_STEPS]
        with mock.patch.object(migrations, "APP_STEPS", steps):
            app = self.create_app()
        self.assertEqual(user_version(self.paths.app_db), 2, "v3 는 롤백되고 v2 에 남는다")
        backup = migrations.app_backup_path(self.paths.app_db, 0)
        self.assertTrue(backup.exists(), "실패하면 백업을 남긴다")
        problems = app.state.startup_problems
        self.assertTrue(any(p.startswith(models.MigrationError.code) for p in problems), problems)
        with app.state.session_factory() as s:
            # 롤백되어 행은 바뀌지 않았다(다음 시작 때 다시 시도한다)
            self.assertEqual(s.query(models.JobFile).filter_by(idx=1).one().filename, NAME)
        self.flush_logs()
        text = b"".join(p.read_bytes() for p in self.log_files())
        self.assertIn(b"event=migration_failed", text)
        self.assertIn(b"code=E_MIGRATION_FAILED", text)
        self.assertNotIn(TRACEBACK, text)
        for needle in needles():
            self.assertNotIn(needle, text)
        app.state.session_factory.kw["bind"].dispose()
        self.app = None

        # 다음 시작(실패 주입 없음)에서 v3 가 끝나고 백업이 지워진다
        self.create_app()
        self.assertEqual(user_version(self.paths.app_db), 3)
        self.assertFalse(backup.exists())
        raw = self.paths.app_db.read_bytes()
        for needle in needles():
            self.assertNotIn(needle, raw)


class LoggingTests(Base):
    def test_sanitizing_formatter_masks_paths_in_message_and_exception(self):
        fmt = logging_setup.SanitizingFormatter(logging_setup.roots_for(self.paths))
        target = self.paths.uploads / f"abc_0_{SPACED}"
        try:
            raise OSError(f"cannot open '{target}'")
        except OSError:
            record = logging.LogRecord("app.x", logging.ERROR, __file__, 1,
                                       "실패 %s", (self.paths.outputs / "j" / NAME,), sys.exc_info())
        out = fmt.format(record)
        self.assertIn("<outputs>/…", out)
        self.assertIn("<uploads>/…", out)
        self.assertNotIn(str(self.paths.data), out)
        self.assertNotIn(NAME, out)
        self.assertNotIn(SPACED, out)
        self.assertIn("Traceback", out, "콘솔에는 경로를 가린 traceback 이 남는다")

    def test_file_log_is_deny_by_default(self):
        log_dir = self.paths.data / "logs"
        target = logging_setup.configure(self.paths, log_dir)
        log = logging.getLogger("app.deny_test")
        log.info("이벤트 아님 %s", NAME)
        log.warning("경고 %s", NAME)
        logging_setup.event(log, "job_finished", status="done", cells=3, elapsed_ms=10, code=None)
        logging_setup.event(log, "not_allowed_event", value=1)
        logging_setup.event(log, "batch_done", cells=NAME, ms=1)
        try:
            raise RuntimeError(NAME)
        except RuntimeError:
            log.exception("예외 %s", NAME, extra={"code": errors.E_WRITE})
        self.flush_logs()
        lines = target.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 4, lines)
        self.assertIn("event=log_warning logger=app", lines[0])
        self.assertIn("event=job_finished status=done cells=3 elapsed_ms=10 code=None", lines[1])
        self.assertIn("event=batch_done cells=<redacted> ms=1", lines[2])
        self.assertIn("event=log_error logger=app code=E_WRITE", lines[3])
        self.assertNotIn("not_allowed_event", "\n".join(lines))
        self.assertNotIn("홍길동", "\n".join(lines))
        self.assertNotIn("Traceback", "\n".join(lines))

    def test_third_party_loggers_warning_only(self):
        logging_setup.configure(self.paths, self.paths.data / "logs")
        for name in ("uvicorn", "uvicorn.access", "transformers", "torch"):
            self.assertEqual(logging.getLogger(name).level, logging.WARNING, name)

    def test_no_stream_handler_when_stderr_is_none(self):
        with mock.patch.object(sys, "stderr", None):
            target = logging_setup.configure(self.paths, self.paths.data / "logs")
            handlers = [h for h in logging.getLogger().handlers
                        if getattr(h, logging_setup._MARK, False)]
        self.assertIsNotNone(target)
        self.assertEqual([type(h).__name__ for h in handlers], ["QuietRotatingFileHandler"])
        fh = handlers[0]
        self.assertEqual((fh.maxBytes, fh.backupCount), (5 * 1024 * 1024, 3))

    def test_old_logs_pruned_at_startup(self):
        log_dir = self.paths.data / "logs"
        log_dir.mkdir(parents=True)
        old = log_dir / "voc-masker.log.2"
        fresh = log_dir / "voc-masker.log.1"
        other = log_dir / "keep.txt"
        for p in (old, fresh, other):
            p.write_text("x")
        eight_days = time.time() - 8 * 86400
        os.utime(old, (eight_days, eight_days))
        os.utime(other, (eight_days, eight_days))
        self.create_app()
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())
        self.assertTrue(other.exists())

    def test_log_dir_defaults(self):
        with mock.patch.dict(os.environ, {"VOCMASK_LOG_DIR": str(self.root / "L")}):
            self.assertEqual(config.log_dir(), (self.root / "L").resolve())
        env = {k: v for k, v in os.environ.items() if k != "VOCMASK_LOG_DIR"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(config.log_dir(self.paths.data), (self.paths.data / "logs").resolve())
        fake_os = mock.Mock(name="os")
        fake_os.name = "nt"
        fake_os.environ = {"LOCALAPPDATA": str(self.root / "LAD")}
        with mock.patch.object(config, "os", fake_os):
            self.assertEqual(config.log_dir(), (self.root / "LAD" / "voc-masker" / "logs").resolve())
            fake_os.environ["VOCMASK_DATA_DIR"] = str(self.root / "D")
            self.assertEqual(config.log_dir(self.root / "D"), (self.root / "D" / "logs").resolve())


if __name__ == "__main__":
    unittest.main(verbosity=2)
