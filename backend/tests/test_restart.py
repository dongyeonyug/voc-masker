"""S2: 하이브리드 상태 영속화와 재시작 후 지연 복원.

Run: .venv/bin/python -m tests.test_restart
"""
from __future__ import annotations

import json
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openpyxl import Workbook, load_workbook

from app import config
from app.core import column_policy, excel_io, grouping
from app.engines import regex_only
from app.jobs import errors, retention
from app.jobs.plans import PlanStore
from app.jobs.review import ReviewService
from app.jobs.runner import E_INTERRUPTED, JobRunner
from app.store import models
from app.store.work_db import WorkDB
from tests.fixtures import make_v080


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


def _new_id(suffix: str) -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S_") + suffix


class RestartBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="voc-restart-", ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.paths = _make_paths(self.root)
        self.session = models.make_session_factory(self.paths.app_db_url)
        self.runner, self.review = self.instance()

    def tearDown(self):
        self.session.kw["bind"].dispose()
        self.temp.cleanup()

    def instance(self, engine=None):
        """재시작 모사: 메모리 상태가 없는 새 JobRunner/ReviewService."""
        runner = JobRunner(self.paths, self.session, engine or (lambda _: regex_only.Engine()))
        return runner, ReviewService(self.paths, runner)

    def sample(self, name="sample.xlsx", headers=None, rows=6):
        path = self.paths.uploads / name
        wb = Workbook(); ws = wb.active; ws.title = "접수"
        ws.append(headers or ["APLCNT_NM", "TELNO", "QSTN_CN", "PRCS_STTS"])
        for i in range(rows):
            ws.append([f"김가{chr(0xac00 + i % 50)}", f"010-1234-{i:04d}",
                       f"합성 테스트 {i}번 문의입니다. 연락은 010-1234-{i:04d} 번호로 주세요.", "접수"])
        wb.save(path); wb.close()
        return path

    def wait(self, state, timeout=20):
        deadline = time.monotonic() + timeout
        while state.status in ("queued", "running") and time.monotonic() < deadline:
            time.sleep(.01)
        return state

    def start_actions(self, runner, paths, changes=None):
        plan = PlanStore().create([(p, p.name) for p in paths])
        actions = column_policy.resolve(plan.groups, changes or [])
        return self.wait(runner.create([(p, p.name) for p in paths], column_actions=actions))

    def confirm(self, review, job_id):
        for row in review.list_rows(job_id, limit=200):
            for cell in row["cells"]:
                d = review.detail(job_id, cell["id"])
                if d["review_required"] and not d["blocked"]:
                    review.acknowledge(job_id, cell["id"], d["revision"])

    def job_row(self, job_id):
        with self.session() as s:
            return s.get(models.Job, job_id)

    def file_rows(self, job_id):
        with self.session() as s:
            return s.query(models.JobFile).filter_by(job_id=job_id).count()

    def spy_open(self):
        return mock.patch.object(WorkDB, "open_existing", side_effect=WorkDB.open_existing)


class RestartFlowTests(RestartBase):
    def test_cancel_restart_resume_review_restart(self):
        def cancelling(_):
            engine = regex_only.Engine()
            original = engine.detect

            def detect(texts):
                out = original(texts)
                for st in list(self.runner.jobs.values()):
                    st.cancel.set()
                return out
            engine.detect = detect
            return engine
        self.runner.get_engine = cancelling
        src = self.sample(rows=60)
        job = self.start_actions(self.runner, [src])
        self.assertEqual(job.status, "cancelled", job.error)
        self.assertLess(job.done_cells, job.total_cells)
        row = self.job_row(job.id)
        self.assertEqual((row.status, row.phase), ("cancelled", "cancelled"))
        self.assertTrue(row.resumable)
        self.assertEqual(row.total_cells, job.total_cells)
        self.assertIsNotNone(row.last_activity_at.tzinfo)

        # 재시작 1: 이어하기
        runner2, review2 = self.instance()
        state2 = runner2.get(job.id)
        self.assertIsNotNone(state2)
        self.assertIsNot(state2, job)
        self.assertEqual(state2.status, "cancelled")
        self.assertTrue(state2.resumable)
        self.assertEqual(state2.column_actions, job.column_actions)
        self.assertTrue(runner2.resume(job.id))
        self.wait(state2)
        self.assertEqual(state2.status, "done", state2.error)
        self.assertEqual(state2.done_cells, state2.total_cells)
        self.assertEqual(self.file_rows(job.id), 1, "이어하기 후 JobFile 행이 중복되면 안 된다")

        # 검수 수정
        self.confirm(review2, job.id)
        self.assertTrue(review2.validate(job.id)["can_download"])
        detail = next(review2.detail(job.id, c["id"]) for r in review2.list_rows(job.id)
                      for c in r["cells"] if c["col_key"] == "C")
        review2.add_span(job.id, detail["cell_id"], 0, 2, "name")
        review2.rebuild(job.id)
        self.confirm(review2, job.id)
        self.assertTrue(review2.validate(job.id)["can_download"])
        before = review2.summary(job.id)["workflow"]
        out_before = [f.out_path for f in state2.files]

        # 재시작 2: 다시 열기 · 재출력 · 검증 · 다운로드
        runner3, review3 = self.instance()
        self.assertEqual(review3.summary(job.id)["workflow"], before)
        state3 = runner3.get(job.id)
        self.assertEqual([f.out_path for f in state3.files], out_before)
        self.assertTrue(all(f.plan is not None for f in state3.files))
        review3.download_guard(job.id)
        self.assertGreater(len(review3.grid(job.id)["rows"]), 0)
        review3.rebuild(job.id)
        self.assertTrue(review3.validate(job.id)["can_download"])
        review3.download_guard(job.id)
        self.assertEqual(review3.summary(job.id)["workflow"], before)

    def test_finish_twice_has_no_duplicate_rows(self):
        a, b = self.sample("a.xlsx"), self.sample("b.xlsx")
        job = self.start_actions(self.runner, [a, b])
        self.assertEqual(job.status, "done", job.error)
        with self.session() as s:
            stats = s.query(models.JobStat).filter_by(job_id=job.id).count()
        self.assertEqual(self.file_rows(job.id), 2)
        db = WorkDB(self.paths.work / f"{job.id}.db")
        self.runner._finish(job, db, "done")
        self.assertEqual(self.file_rows(job.id), 2)
        with self.session() as s:
            self.assertEqual(s.query(models.JobStat).filter_by(job_id=job.id).count(), stats)

    def test_checkpoint_roundtrip_keys(self):
        job = self.start_actions(self.runner, [self.sample()])
        cp = json.loads(json.dumps(job.to_checkpoint()))
        restored = type(job).from_checkpoint(cp)
        self.assertEqual(restored.column_actions, job.column_actions)
        self.assertTrue(all(isinstance(k[0], int) for k in restored.column_actions))
        self.assertEqual([(f.idx, f.name, f.path, f.out_path, f.status) for f in restored.files],
                         [(f.idx, f.name, f.path, f.out_path, f.status) for f in job.files])
        self.assertEqual(restored.files[0].header_rows, job.files[0].current_header_rows())
        for key in ("mask_style", "combined_path", "manual_columns", "resumed", "engine_name", "overrides"):
            self.assertEqual(getattr(restored, key), getattr(job, key))

    def test_changed_original_refuses_validation(self):
        src = self.sample()
        job = self.start_actions(self.runner, [src])
        wb = load_workbook(src); wb.active.insert_rows(1, 3); wb.save(src); wb.close()
        runner2, review2 = self.instance()
        state = runner2.get(job.id)
        self.assertEqual(state.legacy_reason, "원본 변경")
        with self.assertRaises(ValueError):
            review2.validate(job.id)


class RestorePolicyTests(RestartBase):
    def test_overrides_and_actions_paths_identical_after_restart(self):
        over_src = self.sample("over.xlsx")
        other = self.sample("other.xlsx", ["키", "본문", "메모"])
        over = self.wait(self.runner.create([(over_src, over_src.name), (other, other.name)],
                                            overrides={(0, "접수", "D"): "freetext", (1, "접수", "C"): "skip"}))
        self.assertEqual(over.status, "done", over.error)
        self.assertGreater(over.manual_columns, 0)
        act = self.start_actions(self.runner, [self.sample("act.xlsx")],
                                 [{"group": "g1", "col_key": "A", "mode": "keep"}])
        self.assertEqual(act.status, "done", act.error)
        before = {}
        for job in (over, act):
            blockers = self.review.validate(job.id)["blockers"]
            before[job.id] = (blockers, self.review.summary(job.id)["workflow"],
                              [(g.gid, g.signature) for g in job.groups], job.snapshot()["form_groups"])
        runner2, review2 = self.instance()
        for job in (over, act):
            state = runner2.get(job.id)
            self.assertEqual(review2.summary(job.id)["workflow"], before[job.id][1])
            self.assertEqual([(g.gid, g.signature) for g in state.groups], before[job.id][2])
            self.assertEqual(state.snapshot()["form_groups"], before[job.id][3])
            self.assertEqual(state.manual_columns, job.manual_columns)
            self.assertEqual(review2.validate(job.id)["blockers"], before[job.id][0])

    def test_build_groups_deterministic(self):
        a, b = self.sample("a.xlsx"), self.sample("b.xlsx", ["키", "본문", "메모"])
        def gids():
            plans = {0: excel_io.plan_workbook(a), 1: excel_io.plan_workbook(b)}
            names = {0: "a.xlsx", 1: "b.xlsx"}
            return [(g.gid, g.signature, [(m.file_idx, m.sheet) for m in g.members])
                    for g in grouping.build_groups(plans, names)]
        first, second = gids(), gids()
        self.assertEqual(first, second)
        self.assertEqual([g[0] for g in first], ["g1", "g2"])


class ConcurrencyTests(RestartBase):
    def setUp(self):
        super().setUp()
        self.job = self.start_actions(self.runner, [self.sample()])
        self.assertEqual(self.job.status, "done", self.job.error)

    def test_twenty_threads_one_object_one_open(self):
        runner2, _ = self.instance()
        barrier = threading.Barrier(20)
        got, errors = [], []

        def call():
            try:
                barrier.wait()
                got.append(runner2.get(self.job.id))
            except Exception as exc:  # pragma: no cover - 실패 보고용
                errors.append(exc)
        with self.spy_open() as spy:
            threads = [threading.Thread(target=call) for _ in range(20)]
            for t in threads: t.start()
            for t in threads: t.join(20)
        self.assertEqual(errors, [])
        self.assertEqual(len(got), 20)
        self.assertIsNotNone(got[0])
        self.assertTrue(all(g is got[0] for g in got))
        self.assertEqual(spy.call_count, 1)

    def test_negative_cache(self):
        ghost = _new_id("f00d")
        with self.session() as s:
            s.add(models.Job(id=ghost, status="done")); s.commit()
        runner2, _ = self.instance()
        with self.spy_open() as spy:
            self.assertIsNone(runner2.get(ghost))
            self.assertIsNone(runner2.get(ghost))
        self.assertEqual(spy.call_count, 1)
        # 행이 없는 작업도 None, 반복해도 같다
        self.assertIsNone(runner2.get(_new_id("beef")))

    def test_peek_never_restores(self):
        runner2, _ = self.instance()
        with self.spy_open() as spy:
            self.assertIsNone(runner2.peek(self.job.id))
            self.assertIsNone(runner2.peek(".."))
        self.assertEqual(spy.call_count, 0)
        self.assertNotIn(self.job.id, runner2.jobs)

    def test_restore_does_not_hold_runner_lock(self):
        runner2, _ = self.instance()
        started, release = threading.Event(), threading.Event()
        original = excel_io.plan_workbook

        def slow(*args, **kwargs):
            started.set()
            release.wait(10)
            return original(*args, **kwargs)
        result = {}
        with mock.patch.object(excel_io, "plan_workbook", side_effect=slow):
            t = threading.Thread(target=lambda: result.setdefault("state", runner2.get(self.job.id)))
            t.start()
            self.assertTrue(started.wait(10))
            acquired = runner2._lock.acquire(timeout=0.5)
            self.assertTrue(acquired, "복원 중에도 JobRunner._lock 을 바로 잡을 수 있어야 한다")
            runner2._lock.release()
            self.assertIsNone(runner2.peek(self.job.id))
            release.set()
            t.join(20)
        self.assertIsNotNone(result.get("state"))

    def test_purging_and_pending_not_restored(self):
        runner2, review2 = self.instance()
        runner2.purging.add(self.job.id)
        self.assertIsNone(runner2.get(self.job.id))
        runner2.purging.discard(self.job.id)
        with self.session() as s:
            s.get(models.Job, self.job.id).purge_state = "pending"; s.commit()
        with self.spy_open() as spy:
            self.assertIsNone(runner2.get(self.job.id))
        self.assertEqual(spy.call_count, 0)
        with self.assertRaises(LookupError):
            review2.summary(self.job.id)


class LegacyTests(RestartBase):
    def test_v080_work_db_is_legacy_and_deletable(self):
        job_id = _new_id("0080")
        with self.session() as s:
            s.add(models.Job(id=job_id, status="done", app_version="0.8.0", cell_count=1)); s.commit()
        make_v080.make_work_db(self.paths.work / f"{job_id}.db")
        state = self.runner.get(job_id)
        self.assertIsNotNone(state)
        self.assertTrue(state.legacy)
        self.assertTrue(self.job_row(job_id).legacy)
        self.assertFalse(self.runner.resume(job_id))
        with self.assertRaises(ValueError):
            self.review.summary(job_id)
        removed = retention.purge(self.paths, self.session, job_id)
        self.assertTrue(removed)
        self.assertFalse((self.paths.work / f"{job_id}.db").exists())


class RouteTests(RestartBase):
    def serve(self, app):
        import uvicorn
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="critical", access_log=False, lifespan="off"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(server.started)
        self.addCleanup(lambda: (setattr(server, "should_exit", True), thread.join(5)))
        self.base = f"http://127.0.0.1:{port}"

    def call(self, method, path):
        req = urllib.request.Request(self.base + path, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"null")

    def create_app(self):
        from app.main import create_app
        previous = config.PATHS
        config.PATHS = self.paths
        try:
            return create_app()
        finally:
            config.PATHS = previous

    def test_interrupted_job_after_create_app(self):
        def cancelling(_):
            engine = regex_only.Engine()
            original = engine.detect

            def detect(texts):
                out = original(texts)
                for st in list(self.runner.jobs.values()):
                    st.cancel.set()
                return out
            engine.detect = detect
            return engine
        self.runner.get_engine = cancelling
        job = self.start_actions(self.runner, [self.sample(rows=60)])
        self.assertEqual(job.status, "cancelled")
        # 처리 도중 꺼진 것처럼 app.db 와 job_state 를 running 으로 되돌린다
        with self.session() as s:
            s.get(models.Job, job.id).status = "running"; s.commit()
        db = WorkDB.open_existing(self.paths.work / f"{job.id}.db")
        cp = db.get_meta("job_state"); cp["status"] = cp["phase"] = "running"; cp["error"] = None
        db.set_meta("job_state", cp); db.close()

        app = self.create_app()
        row = self.job_row(job.id)
        self.assertEqual((row.status, row.error), ("cancelled", E_INTERRUPTED), "create_app 이 끝나면 정리돼 있어야 한다")
        self.assertTrue(row.resumable)
        self.serve(app)
        code, body = self.call("GET", f"/api/jobs/{job.id}")
        self.assertEqual(code, 200, body)
        self.assertEqual((body["status"], body["error_code"], body["error"]),
                         ("cancelled", E_INTERRUPTED, errors.message(E_INTERRUPTED)))
        code, body = self.call("POST", f"/api/jobs/{job.id}/resume")
        self.assertEqual(code, 200, body)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            code, body = self.call("GET", f"/api/jobs/{job.id}")
            if body["status"] not in ("queued", "running"):
                break
            time.sleep(.05)
        self.assertEqual(body["status"], "done", body)
        code, body = self.call("DELETE", f"/api/jobs/{job.id}/data")
        self.assertEqual(code, 200, body)
        self.assertTrue(body["removed"])
        code, body = self.call("GET", f"/api/jobs/{job.id}")
        self.assertEqual(code, 410, body)

    def test_410_404_409_and_400(self):
        done = self.start_actions(self.runner, [self.sample()])
        pending = self.start_actions(self.runner, [self.sample("p.xlsx")])
        purged, user_purged, legacy, unknown = _new_id("0001"), _new_id("0002"), _new_id("0003"), _new_id("0004")
        with self.session() as s:
            s.add(models.Job(id=purged, status="done", purge_state="purged", purge_reason="retention:3",
                             purged_at=datetime.now(timezone.utc)))
            s.add(models.Job(id=user_purged, status="done", purge_state="purged", purge_reason="user"))
            s.add(models.Job(id=legacy, status="done", legacy=True))
            s.get(models.Job, pending.id).purge_state = "pending"
            s.commit()
        make_v080.make_work_db(self.paths.work / f"{legacy}.db")
        app = self.create_app()
        self.serve(app)

        code, body = self.call("GET", f"/api/jobs/{purged}")
        self.assertEqual(code, 410)
        self.assertEqual(body["detail"]["message"], "보관 기간(3일) 경과로 삭제")
        code, body = self.call("GET", f"/api/jobs/{user_purged}/review/summary")
        self.assertEqual((code, body["detail"]["message"]), (410, "사용자 삭제"))
        for path in (f"/api/jobs/{pending.id}", f"/api/jobs/{pending.id}/review/summary",
                     f"/api/jobs/{pending.id}/review/grid"):
            code, body = self.call("GET", path)
            self.assertEqual(code, 410, (path, body))
        code, body = self.call("GET", f"/api/jobs/{unknown}")
        self.assertEqual(code, 404)
        code, body = self.call("GET", "/api/jobs/abc")
        self.assertEqual(code, 400)
        code, body = self.call("GET", f"/api/jobs/{legacy}")
        self.assertEqual((code, body["legacy"]), (200, True))
        code, body = self.call("GET", f"/api/jobs/{legacy}/review/summary")
        self.assertEqual((code, body["detail"]), (409, "이전 버전 작업: 삭제만 가능"))
        code, body = self.call("GET", f"/api/jobs/{done.id}/review/summary")
        self.assertEqual(code, 200, body)
        code, body = self.call("GET", "/api/data")
        flags = {i["job_id"]: i["legacy"] for i in body["items"]}
        self.assertTrue(flags[legacy]); self.assertFalse(flags[done.id])
        code, body = self.call("GET", "/api/jobs")
        self.assertTrue(any(j["id"] == done.id and j["has_data"] for j in body["jobs"]))
        code, body = self.call("DELETE", f"/api/jobs/{legacy}/data")
        self.assertEqual(code, 200, body)
        self.assertFalse((self.paths.work / f"{legacy}.db").exists())


if __name__ == "__main__":
    unittest.main()
