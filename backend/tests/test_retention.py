"""S3: 보관 정책과 삭제 정확성.

Run: .venv/bin/python -m tests.test_retention
"""
from __future__ import annotations

import json
import os
import pathlib
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openpyxl import Workbook

from app import config
from app.core import column_policy, excel_io
from app.engines import regex_only
from app.jobs import retention
from app.jobs.plans import PlanStore
from app.jobs.review import ReviewService
from app.jobs.runner import JobRunner, JobState
from app.store import models
from app.store.work_db import WorkDB

UTC = timezone.utc
T0 = datetime(2026, 11, 1, 3, 0, 0, tzinfo=UTC)
FAST = (0.0, 0.0, 0.0)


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


def _new_id(when: datetime | None = None) -> str:
    return (when or datetime.now()).strftime("%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:4]


def _at(value: datetime):
    return lambda: value


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="voc-retention-", ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.paths = _make_paths(self.root)
        self.session = models.make_session_factory(self.paths.app_db_url)
        self.plans = PlanStore()
        self.runner = JobRunner(self.paths, self.session, lambda _: regex_only.Engine())
        self.review = ReviewService(self.paths, self.runner)

    def tearDown(self):
        self.session.kw["bind"].dispose()
        self.temp.cleanup()

    # -- 준비 ---------------------------------------------------------- #

    def ctx(self, runner=None):
        return {"paths": self.paths, "session_factory": self.session,
                "runner": runner if runner is not None else self.runner, "plans": self.plans}

    def sweep(self, now: datetime, runner=None):
        return retention.sweep_once(_at(now), **self.ctx(runner))

    def purge(self, job_id, reason="user", now=None, runner=None):
        return retention.purge_job_safely(job_id, reason, _at(now or datetime.now(UTC)), **self.ctx(runner))

    def policy(self, value):
        retention.set_policy(self.session, value)

    def upload(self, name=None, content=b"PK-fake"):
        path = self.paths.uploads / (name or f"{uuid.uuid4().hex}_0.xlsx")
        path.write_bytes(content)
        return path

    def xlsx_upload(self, name=None, rows=6):
        path = self.paths.uploads / (name or f"{uuid.uuid4().hex}_0.xlsx")
        wb = Workbook(); ws = wb.active; ws.title = "접수"
        ws.append(["APLCNT_NM", "TELNO", "QSTN_CN", "PRCS_STTS"])
        for i in range(rows):
            ws.append([f"김가{chr(0xac00 + i % 50)}", f"010-1234-{i:04d}",
                       f"합성 테스트 {i}번 문의입니다. 연락은 010-1234-{i:04d} 번호로 주세요.", "접수"])
        wb.save(path); wb.close()
        return path

    def seed(self, *, status="done", last=T0, download=None, uploads=None, legacy=False,
             purge_state="none", job_id=None):
        """app.db 행 + WAL 작업 DB + 산출물 + 업로드. legacy 면 job_upload 행 없이 meta 만 둔다."""
        job_id = job_id or _new_id()
        uploads = [self.upload()] if uploads is None else uploads
        with self.session() as s:
            s.add(models.Job(id=job_id, status=status, phase=status, last_activity_at=last,
                             first_download_at=download, purge_state=purge_state,
                             cell_count=12, span_count=5, file_count=len(uploads)))
            s.add(models.JobStat(job_id=job_id, type="phone", count=5))
            if not legacy:
                for u in uploads:
                    s.add(models.JobUpload(job_id=job_id, upload_name=u.name))
            s.commit()
        db = WorkDB(self.paths.work / f"{job_id}.db")
        db.set_meta("upload_paths", [str(u.resolve()) for u in uploads])
        db.close()
        out = self.paths.outputs / job_id
        out.mkdir(parents=True, exist_ok=True)
        (out / "0_x_마스킹_r0.xlsx").write_bytes(b"out")
        return job_id

    def files(self, job_id):
        base = self.paths.work / f"{job_id}.db"
        return [base, Path(f"{base}-wal"), Path(f"{base}-shm"), self.paths.outputs / job_id]

    def assertGone(self, job_id):
        left = [p for p in self.files(job_id) if p.exists()]
        self.assertEqual(left, [], f"남은 파일: {left}")

    def assertKept(self, job_id):
        self.assertTrue((self.paths.work / f"{job_id}.db").exists())
        self.assertTrue((self.paths.outputs / job_id).exists())

    def row(self, job_id):
        with self.session() as s:
            return s.get(models.Job, job_id)

    def audits(self, job_id, action):
        with self.session() as s:
            return [a.detail for a in s.query(models.Audit).filter_by(job_id=job_id, action=action)]

    def real_job(self, rows=6):
        src = self.xlsx_upload(rows=rows)
        plan = PlanStore().create([(src, src.name)])
        actions = column_policy.resolve(plan.groups, [])
        state = self.runner.create([(src, src.name)], column_actions=actions)
        deadline = time.monotonic() + 20
        while state.status in ("queued", "running") and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(state.status, "done", state.error)
        return state, src

    def set_row(self, job_id, **values):
        with self.session() as s:
            job = s.get(models.Job, job_id)
            for k, v in values.items():
                setattr(job, k, v)
            s.commit()


class PolicyBoundaryTests(Base):
    def test_default_policy_and_validation(self):
        self.assertEqual(retention.get_policy(self.session), "7")
        with self.assertRaises(ValueError):
            retention.set_policy(self.session, "5")
        for p in retention.POLICIES:
            self.policy(p)
            self.assertEqual(retention.get_policy(self.session), p)

    def test_day_boundaries(self):
        for days in (1, 3, 7):
            with self.subTest(days=days):
                self.policy(str(days))
                job = self.seed(last=T0)
                got = self.sweep(T0 + timedelta(days=days) - timedelta(minutes=1))
                self.assertNotIn(job, got["purged"])
                self.assertKept(job)
                now = T0 + timedelta(days=days, seconds=1)
                got = self.sweep(now)
                self.assertIn(job, got["purged"])
                self.assertGone(job)
                row = self.row(job)
                self.assertEqual((row.purge_state, row.purge_reason), ("purged", f"retention:{days}"))
                self.assertEqual(row.purged_at, now)
                self.assertIsNotNone(row.purged_at.tzinfo)

    def test_seven_days_exact_boundary(self):
        job = self.seed(last=T0)
        self.sweep(T0 + timedelta(days=6, hours=23, minutes=59))
        self.assertKept(job)
        self.sweep(T0 + timedelta(days=7))
        self.assertKept(job)
        self.sweep(T0 + timedelta(days=7, seconds=1))
        self.assertGone(job)

    def test_immediate(self):
        self.policy("immediate")
        downloaded = self.seed(last=T0, download=T0)
        undownloaded = self.seed(last=T0)
        reviewed = self.seed(last=T0 + timedelta(minutes=30), download=T0)

        self.sweep(T0 + timedelta(minutes=9, seconds=59))
        self.assertKept(downloaded)
        got = self.sweep(T0 + timedelta(minutes=10, seconds=1))
        self.assertEqual(got["purged"], [downloaded])
        self.assertEqual(self.row(downloaded).purge_reason, "immediate")
        # 검수 활동이 기한을 연장한다: max(다운로드, 마지막 활동) + 10분
        self.sweep(T0 + timedelta(minutes=39, seconds=59))
        self.assertKept(reviewed)
        self.sweep(T0 + timedelta(minutes=40, seconds=1))
        self.assertGone(reviewed)
        # 다운로드하지 않은 작업은 24시간
        self.sweep(T0 + timedelta(hours=23, minutes=59))
        self.assertKept(undownloaded)
        self.sweep(T0 + timedelta(hours=24, seconds=1))
        self.assertGone(undownloaded)

    def test_immediate_real_review_activity_extends(self):
        self.policy("immediate")
        state, _ = self.real_job()
        self.runner.touch(state.id, downloaded=True)
        row = self.row(state.id)
        self.assertIsNotNone(row.first_download_at, "touch(downloaded=True) 가 app.db 에 기록해야 한다")
        old = datetime.now(UTC) - timedelta(hours=1)
        self.set_row(state.id, first_download_at=old, last_activity_at=old)
        # 실제 검수 조작(MUTATING) → last_activity_at 갱신
        span_id = next(p["span_id"] for r in self.review.list_rows(state.id, limit=200) for c in r["cells"]
                       for p in self.review.detail(state.id, c["id"])["pieces"] if p["kind"] == "span")
        self.review.release_span(state.id, span_id)
        activity = self.row(state.id).last_activity_at
        self.assertGreater(activity, old + timedelta(minutes=50))
        self.sweep(activity + timedelta(minutes=9, seconds=59))
        self.assertKept(state.id)
        self.sweep(activity + timedelta(minutes=10, seconds=1))
        self.assertGone(state.id)

    def test_never(self):
        self.policy("never")
        job = self.seed(last=T0)
        self.sweep(T0 + timedelta(days=4000))
        self.assertKept(job)
        self.assertEqual(self.row(job).purge_state, "none")

    def test_running_jobs_never_deleted(self):
        self.policy("1")
        running = self.seed(status="running", last=T0)
        queued = self.seed(status="queued", last=T0)
        self.sweep(T0 + timedelta(days=400))
        self.assertKept(running); self.assertKept(queued)
        # 메모리 상태가 queued 이면 app.db 가 done 이어도 지우지 않는다
        done = self.seed(last=T0)
        self.runner.jobs[done] = JobState(id=done, status="queued")
        self.assertEqual(self.purge(done).outcome, "active")
        self.sweep(T0 + timedelta(days=400))
        self.assertKept(done)
        self.assertEqual(self.purge(running).outcome, "active")


class UploadTests(Base):
    def age(self, path, minutes):
        t = time.time() - minutes * 60
        os.utime(path, (t, t))

    def test_unstarted_upload_grace(self):
        self.policy("never")
        young, old = self.upload(), self.upload()
        self.age(young, 59); self.age(old, 61)
        protected = self.xlsx_upload()
        self.plans.create([(protected, protected.name)])
        self.age(protected, 61)
        got = self.sweep(datetime.now(UTC))
        self.assertTrue(young.exists())
        self.assertFalse(old.exists())
        self.assertTrue(protected.exists(), "PlanStore 가 참조하면 보호한다")
        self.assertEqual(got["uploads"], 1)

    def test_upload_grace_by_policy(self):
        u = self.upload()
        self.age(u, 61)
        for p in ("7", "immediate"):
            self.policy(p)
            self.sweep(datetime.now(UTC))
            self.assertTrue(u.exists(), p)
        self.age(u, 24 * 60 + 1)
        self.sweep(datetime.now(UTC))
        self.assertFalse(u.exists())

    def test_upload_of_live_job_protected(self):
        self.policy("never")
        u = self.upload()
        job = self.seed(uploads=[u])
        self.age(u, 600)
        self.sweep(datetime.now(UTC))
        self.assertTrue(u.exists())
        self.assertKept(job)

    def test_orphan_files(self):
        self.policy("1")
        old_id = _new_id(datetime.now() - timedelta(days=3))
        new_id = _new_id()
        for jid in (old_id, new_id):
            (self.paths.work / f"{jid}.db").write_bytes(b"x")
            (self.paths.outputs / jid).mkdir()
        got = self.sweep(datetime.now(UTC))
        self.assertEqual(got["purged"], [old_id])
        self.assertTrue((self.paths.work / f"{new_id}.db").exists())
        # mtime 이 오래되면 작업 번호가 새것이어도 고아로 지운다
        for p in ((self.paths.work / f"{new_id}.db"), self.paths.outputs / new_id):
            t = time.time() - 2 * 86400
            os.utime(p, (t, t))
        got = self.sweep(datetime.now(UTC))
        self.assertEqual(got["purged"], [new_id])


class LockTests(Base):
    def test_workflow_lock_held_skips_cycle(self):
        self.policy("1")
        state, _ = self.real_job()
        self.set_row(state.id, last_activity_at=datetime.now(UTC) - timedelta(days=2))
        held, release = threading.Event(), threading.Event()

        def hold():
            with state.workflow_lock:
                held.set()
                release.wait(10)
        t = threading.Thread(target=hold); t.start()
        self.assertTrue(held.wait(5))
        try:
            got = self.sweep(datetime.now(UTC))
            self.assertEqual(got["busy"], [state.id])
            self.assertKept(state.id)
            self.assertEqual(self.row(state.id).purge_state, "none")
            self.assertNotIn(state.id, self.runner.purging)
            # 수동 삭제는 409 대상(busy)
            self.assertEqual(self.purge(state.id).outcome, "busy")
        finally:
            release.set(); t.join(5)
        got = self.sweep(datetime.now(UTC))
        self.assertEqual(got["purged"], [state.id])
        self.assertGone(state.id)
        self.assertNotIn(state.id, self.runner.jobs)
        self.assertIsNone(self.runner.get(state.id))

    def test_sweep_and_manual_delete_concurrently(self):
        self.policy("1")
        job = self.seed(last=T0)
        now = T0 + timedelta(days=3)
        barrier = threading.Barrier(2)
        errors, outcomes = [], []

        def sweeper():
            try:
                barrier.wait(5); outcomes.append(("sweep", self.sweep(now)))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        def manual():
            try:
                barrier.wait(5); outcomes.append(("user", self.purge(job, now=now).outcome))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
        threads = [threading.Thread(target=sweeper), threading.Thread(target=manual)]
        for t in threads: t.start()
        for t in threads: t.join(20)
        self.assertEqual(errors, [])
        self.assertGone(job)
        self.assertEqual(len(self.audits(job, "purged")), 1, outcomes)
        self.assertEqual(self.audits(job, "purge_failed"), [])
        self.assertEqual(self.row(job).purge_state, "purged")

    def test_restore_and_purge_interleaved(self):
        """B3: get() 의 복원 단계와 purge_job_safely 를 배리어로 교차시킨다."""
        state, _ = self.real_job()
        for order in ("purge_after_barrier", "purge_first"):
            with self.subTest(order=order):
                if order == "purge_first":
                    state, _ = self.real_job()
                runner2 = JobRunner(self.paths, self.session, lambda _: regex_only.Engine())
                barrier = threading.Barrier(2, timeout=10)
                original = excel_io.plan_workbook
                first = threading.Event()

                def slow(*args, **kwargs):
                    if not first.is_set():
                        first.set()
                        barrier.wait()
                        if order == "purge_first":
                            time.sleep(0.3)
                    return original(*args, **kwargs)
                result, errors = {}, []

                def restore():
                    try:
                        result["state"] = runner2.get(state.id)
                    except Exception as exc:  # noqa: BLE001
                        errors.append(exc)
                with mock.patch.object(excel_io, "plan_workbook", side_effect=slow):
                    t = threading.Thread(target=restore); t.start()
                    barrier.wait()
                    got = self.purge(state.id, runner=runner2)
                    t.join(20)
                self.assertEqual(errors, [])
                self.assertEqual(got.outcome, "purged")
                self.assertNotIn(state.id, runner2.jobs)
                self.assertNotIn(state.id, runner2.purging)
                self.assertIsNone(runner2.get(state.id))
                self.assertGone(state.id)


class VerifierFixTests(Base):
    """독립 verifier 가 지적한 항목의 회귀 테스트(음성 캐시·복원 락·삭제 중 touch·URI 인코딩)."""

    def new_runner(self):
        return JobRunner(self.paths, self.session, lambda _: regex_only.Engine())

    def test_policy_change_clears_negative_cache(self):
        state, _ = self.real_job()
        old = datetime.now(UTC) - timedelta(days=3)
        self.set_row(state.id, last_activity_at=old)
        self.policy("1")
        runner2 = self.new_runner()
        self.assertIsNone(runner2.get(state.id))
        self.assertIn(state.id, runner2._missing)
        # 정책을 풀어도 음성 캐시가 남아 있으면 계속 410 이다
        self.policy("never")
        self.assertIsNone(runner2.get(state.id))
        runner2.clear_missing()
        self.assertNotIn(state.id, runner2._missing)
        self.assertIsNotNone(runner2.get(state.id))

    def test_forget_drops_restore_lock(self):
        state, _ = self.real_job()
        runner2 = self.new_runner()
        self.assertIsNotNone(runner2.get(state.id))
        self.assertIn(state.id, runner2._restore_locks)
        runner2.forget(state.id)
        self.assertNotIn(state.id, runner2._restore_locks)
        self.assertNotIn(state.id, runner2.jobs)

    def test_touch_skipped_while_purging(self):
        state, _ = self.real_job()
        before = self.row(state.id)
        last, first = before.last_activity_at, before.first_download_at
        with self.runner._lock:
            self.runner.purging.add(state.id)
        try:
            self.runner.touch(state.id, downloaded=True)
        finally:
            with self.runner._lock:
                self.runner.purging.discard(state.id)
        after = self.row(state.id)
        self.assertEqual(after.last_activity_at, last)
        self.assertEqual(after.first_download_at, first)
        self.assertIsNone(after.first_download_at)

    def test_sweep_choice_rechecked_after_activity(self):
        """sweep 이 고른 뒤 검수·다운로드가 있었으면 지우지 않는다. 사용자 직접 삭제는 그대로 지운다."""
        self.policy("1")
        job = self.seed(last=T0)
        # sweep 이 만료로 고른 시점에는 T0 였지만, 그 뒤 활동이 기록된 상황
        fresh = T0 + timedelta(days=5)
        self.set_row(job, last_activity_at=fresh)
        got = self.purge(job, reason="retention:1", now=T0 + timedelta(days=5, hours=1))
        self.assertEqual(got.outcome, "nothing")
        self.assertKept(job)
        # 이미 삭제를 시작한 작업은 다시 판정하지 않고 끝까지 진행한다
        self.set_row(job, purge_state="pending")
        got = self.purge(job, reason="retention:1", now=T0 + timedelta(days=5, hours=1))
        self.assertEqual(got.outcome, "purged")
        self.assertGone(job)
        # 사용자가 직접 지우는 것은 만료와 상관없다
        job2 = self.seed(last=T0 + timedelta(days=5))
        got = self.purge(job2, reason="user", now=T0 + timedelta(days=5, hours=1))
        self.assertEqual(got.outcome, "purged")

    def test_combined_failure_note_has_no_exception_text(self):
        secret = "홍길동\x01 010-1234-5678"
        src = self.xlsx_upload()
        plan = PlanStore().create([(src, src.name)])
        actions = column_policy.resolve(plan.groups, [])
        with mock.patch("app.jobs.runner.combine.combine", side_effect=RuntimeError(secret)):
            state = self.runner.create([(src, src.name), (src, src.name)], column_actions=actions)
            deadline = time.monotonic() + 20
            while state.status in ("queued", "running") and time.monotonic() < deadline:
                time.sleep(.01)
        note = state.combined_note or ""
        self.assertIn("통합하지 못했습니다", note, "통합 경로가 실제로 실패해야 이 테스트가 의미가 있다")
        self.assertNotIn("010-1234-5678", note)
        self.assertNotIn("홍길동", note)
        self.assertNotIn(str(src.name), note)

    def test_friendly_read_error_has_no_exception_text(self):
        from app.core import excel_io
        text = excel_io._friendly(ValueError("셀 홍길동 010-1234-5678 C:/x/원본.xlsx"))
        self.assertNotIn("010", text)
        self.assertNotIn("홍길동", text)
        self.assertNotIn("원본", text)

    def test_open_existing_with_special_characters_in_path(self):
        # 윈도우 파일 이름에는 ? 를 쓸 수 없다
        folder = self.root / ("a b#c%d" if sys.platform == "win32" else "a b#c%d?e")
        folder.mkdir()
        target = folder / "w.db"
        WorkDB(target).close()
        db = WorkDB.open_existing(target)
        self.assertIsNotNone(db)
        db.close()
        self.assertIsNone(WorkDB.open_existing(folder / "none.db"))
        self.assertFalse((folder / "none.db").exists())


class FailureTests(Base):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(retention, "BACKOFF", FAST)
        patcher.start(); self.addCleanup(patcher.stop)

    def failing_unlink(self, predicate):
        original = pathlib.Path.unlink

        def unlink(path, *args, **kwargs):
            if predicate(path):
                raise PermissionError(13, "locked")
            return original(path, *args, **kwargs)
        return mock.patch.object(pathlib.Path, "unlink", unlink)

    def test_wal_unlink_failure_then_retry(self):
        self.policy("1")
        job = self.seed(last=T0)
        db = self.paths.work / f"{job}.db"
        # 다른 연결이 WAL 을 잡고 있다(Windows 잠금 모사)
        holder = sqlite3.connect(db)
        holder.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('x', '1')"); holder.commit()
        self.addCleanup(holder.close)
        self.assertTrue(Path(f"{db}-wal").exists())
        now = T0 + timedelta(days=2)
        with self.failing_unlink(lambda p: p.name.endswith("-wal")):
            got = self.sweep(now)
        self.assertEqual(got["pending"], [job])
        row = self.row(job)
        self.assertEqual((row.purge_state, row.purge_attempts), ("pending", 1))
        self.assertIsNone(row.purged_at)
        self.assertEqual(self.audits(job, "purge_failed"), [retention.E_PURGE_PARTIAL])
        self.assertEqual(self.audits(job, "purged"), [])
        self.assertIsNone(self.runner.get(job))
        if sys.platform == "win32":
            holder.close()  # 윈도우는 열린 파일을 지우지 못하므로 잡고 있던 연결을 먼저 닫는다
        got = self.sweep(now)
        self.assertEqual(got["purged"], [job])
        self.assertGone(job)
        row = self.row(job)
        self.assertEqual((row.purge_state, row.purge_reason, row.purge_attempts), ("purged", "retention:1", 1))

    def test_rmtree_failure_then_retry(self):
        self.policy("1")
        job = self.seed(last=T0)
        now = T0 + timedelta(days=2)
        with mock.patch.object(retention.shutil, "rmtree", side_effect=OSError("busy")):
            got = self.sweep(now)
        self.assertEqual(got["pending"], [job])
        self.assertTrue((self.paths.outputs / job).exists())
        self.assertEqual(self.row(job).purge_attempts, 1)
        self.sweep(now)
        self.assertGone(job)
        self.assertEqual(self.row(job).purge_state, "purged")

    def test_upload_unlink_failure_keeps_db_for_refs(self):
        self.policy("1")
        u = self.upload()
        job = self.seed(last=T0, uploads=[u], legacy=True)   # 참조는 작업 DB 에만 있다
        now = T0 + timedelta(days=2)
        with self.failing_unlink(lambda p: p.name == u.name):
            got = self.sweep(now)
        self.assertEqual(got["pending"], [job])
        self.assertTrue(u.exists())
        self.assertTrue((self.paths.work / f"{job}.db").exists(), "업로드가 남으면 DB 를 지우지 않는다")
        got = self.sweep(now)
        self.assertEqual(got["purged"], [job])
        self.assertFalse(u.exists(), "재시도 때 DB 에서 참조를 다시 찾아 지운다")
        self.assertGone(job)


class ReferenceTests(Base):
    def test_job_upload_protects_shared_upload(self):
        shared = self.upload()
        a = self.seed(uploads=[shared])
        b = self.seed(uploads=[shared])
        self.assertEqual(self.purge(a).outcome, "purged")
        self.assertTrue(shared.exists())
        with self.session() as s:
            self.assertEqual(s.query(models.JobUpload).filter_by(job_id=a).count(), 0)
        self.assertEqual(self.purge(b).outcome, "purged")
        self.assertFalse(shared.exists())

    def test_legacy_uses_raw_ro_reader(self):
        shared, own = self.upload(), self.upload()
        modern = self.seed(uploads=[shared])
        legacy = self.seed(uploads=[shared, own], legacy=True)
        with mock.patch.object(retention, "_upload_refs", wraps=retention._upload_refs) as reader, \
                mock.patch.object(WorkDB, "open_existing", side_effect=WorkDB.open_existing) as opened:
            got = self.purge(legacy)
        self.assertEqual(got.outcome, "purged")
        self.assertIn((self.paths.work / f"{legacy}.db").resolve(),
                      [Path(c.args[0]).resolve() for c in reader.call_args_list])
        self.assertEqual(opened.call_count, 0)
        self.assertFalse(own.exists())
        self.assertTrue(shared.exists(), "다른 작업(job_upload)이 참조하면 보호")
        # legacy 작업이 참조하는 업로드는 다른 작업 삭제에서 보호된다
        legacy2 = self.seed(uploads=[shared], legacy=True)
        self.assertEqual(self.purge(modern).outcome, "purged")
        self.assertTrue(shared.exists())
        self.assertEqual(self.purge(legacy2).outcome, "purged")
        self.assertFalse(shared.exists())

    def test_aggregates_preserved(self):
        state, src = self.real_job()
        with self.session() as s:
            before = s.get(models.Job, state.id)
            agg = (before.cell_count, before.span_count, before.row_count, before.status)
            stats = sorted((x.type, x.count) for x in s.query(models.JobStat).filter_by(job_id=state.id))
            files = s.query(models.JobFile).filter_by(job_id=state.id).count()
        self.assertTrue(stats)
        self.assertEqual(self.purge(state.id).outcome, "purged")
        self.assertFalse(src.exists())
        with self.session() as s:
            after = s.get(models.Job, state.id)
            self.assertEqual((after.cell_count, after.span_count, after.row_count, after.status), agg)
            self.assertEqual(sorted((x.type, x.count) for x in s.query(models.JobStat).filter_by(job_id=state.id)), stats)
            self.assertEqual(s.query(models.JobFile).filter_by(job_id=state.id).count(), files)
        self.assertEqual(self.purge(state.id).outcome, "nothing", "두 번째 삭제는 기록을 남기지 않는다")
        self.assertEqual(len(self.audits(state.id, "purged")), 1)


class TimeTests(Base):
    def test_naive_rejected(self):
        naive = datetime(2026, 11, 1, 3, 0)
        with self.assertRaises(AssertionError):
            retention.job_expired("7", naive, job_id=_new_id(), status="done", last_activity_at=T0)
        with self.assertRaises(AssertionError):
            retention.job_expired("7", T0, job_id=_new_id(), status="done", last_activity_at=naive)
        with self.assertRaises(AssertionError):
            retention.job_expired("immediate", T0, job_id=_new_id(), status="done",
                                  last_activity_at=T0, first_download_at=naive)
        with self.assertRaises(AssertionError):
            retention.file_expired("7", naive, T0)
        with self.assertRaises(AssertionError):
            retention.sweep_once(_at(naive), **self.ctx())
        job = self.seed()
        with self.assertRaises(AssertionError):
            retention.purge_job_safely(job, "user", _at(naive), **self.ctx())
        self.assertKept(job)

    @unittest.skipIf(sys.platform == "win32", "time.tzset 은 윈도우에 없다")
    def test_local_timezone_does_not_change_results(self):
        previous = os.environ.get("TZ")
        results = {}
        try:
            for tz in ("Asia/Seoul", "UTC"):
                os.environ["TZ"] = tz
                time.tzset()
                now_local, now = datetime.now(), datetime.now(UTC)
                old = _new_id(now_local - timedelta(days=7, seconds=1))
                young = _new_id(now_local - timedelta(days=6, hours=23, minutes=59))
                judged = [retention.job_expired("7", now, job_id=j, status="done") for j in (old, young)]
                # legacy 행(last_activity_at 없음)으로 실제 sweep 도 한다
                ids = [self.seed(job_id=j, last=None) for j in (old, young)]
                got = self.sweep(now)
                swept = [j in got["purged"] for j in ids]
                aware = retention.job_expired("1", T0 + timedelta(days=1, seconds=1), job_id=young,
                                              status="done", last_activity_at=T0)
                results[tz] = (judged, swept, aware)
        finally:
            if previous is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = previous
            time.tzset()
        self.assertEqual(results["Asia/Seoul"], results["UTC"])
        self.assertEqual(results["UTC"], ([True, False], [True, False], True))


class RouteTests(Base):
    def serve(self):
        import uvicorn
        from app.main import create_app
        previous = config.PATHS
        config.PATHS = self.paths
        try:
            self.app = create_app()
        finally:
            config.PATHS = previous
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(self.app, log_level="critical", access_log=False, lifespan="off"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(server.started)
        self.addCleanup(lambda: (setattr(server, "should_exit", True), thread.join(5)))
        self.base = f"http://127.0.0.1:{port}"

    def call(self, method, path, body=None, raw=False):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, method=method, data=data,
                                     headers={"Content-Type": "application/json"} if data else {})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = resp.read()
                return resp.status, payload if raw else json.loads(payload or b"null")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"null")

    def test_pending_job_is_410(self):
        state, _ = self.real_job()
        self.set_row(state.id, purge_state="pending", purge_reason="retention:7")
        self.serve()
        for path in (f"/api/jobs/{state.id}", f"/api/jobs/{state.id}/review/summary",
                     f"/api/jobs/{state.id}/review/grid"):
            code, body = self.call("GET", path)
            self.assertEqual(code, 410, (path, body))
        self.assertNotIn(state.id, self.app.state.runner.jobs)
        code, body = self.call("GET", "/api/data")
        self.assertEqual(body["purge_failed"], 1)

    def test_purge_all_never_restores(self):
        a, _ = self.real_job()
        b, _ = self.real_job()
        self.serve()
        with mock.patch.object(WorkDB, "open_existing", side_effect=WorkDB.open_existing) as opened, \
                mock.patch.object(excel_io, "plan_workbook", side_effect=excel_io.plan_workbook) as planned:
            code, body = self.call("DELETE", "/api/data")
        self.assertEqual(code, 200, body)
        self.assertEqual(sorted(body["jobs"]), sorted([a.id, b.id]))
        self.assertEqual((opened.call_count, planned.call_count), (0, 0))
        for job in (a.id, b.id):
            self.assertGone(job)
            self.assertEqual(self.row(job).purge_reason, "user")
            code, body = self.call("GET", f"/api/jobs/{job}")
            self.assertEqual((code, body["detail"]["message"]), (410, "사용자 삭제"))

    def test_manual_delete_route(self):
        state, _ = self.real_job()
        running = self.seed()
        self.serve()
        self.set_row(running, status="running")   # create_app 의 중단 정리 뒤에 실행 중으로 둔다
        app_state = self.app.state.runner.get(state.id)
        self.assertIsNotNone(app_state)
        held, release = threading.Event(), threading.Event()

        def hold():
            with app_state.workflow_lock:
                held.set(); release.wait(10)
        t = threading.Thread(target=hold); t.start()
        self.assertTrue(held.wait(5))
        try:
            code, body = self.call("DELETE", f"/api/jobs/{state.id}/data")
            self.assertEqual(code, 409, body)
        finally:
            release.set(); t.join(5)
        code, body = self.call("DELETE", f"/api/jobs/{running}/data")
        self.assertEqual(code, 409, body)
        self.assertKept(running)
        code, body = self.call("DELETE", f"/api/jobs/{state.id}/data")
        self.assertEqual(code, 200, body)
        self.assertTrue(body["removed"])
        self.assertGone(state.id)
        self.assertNotIn(state.id, self.app.state.runner.jobs)

    def test_policy_change_sweeps_and_410(self):
        state, _ = self.real_job()
        self.set_row(state.id, last_activity_at=datetime.now(UTC) - timedelta(days=2))
        self.serve()
        code, body = self.call("GET", "/api/settings/retention")
        self.assertEqual((code, body["policy"]), (200, "7"))
        code, body = self.call("GET", f"/api/jobs/{state.id}")
        self.assertEqual(code, 200, body)
        code, body = self.call("PUT", "/api/settings/retention", {"policy": "5"})
        self.assertEqual(code, 400, body)
        code, body = self.call("PUT", "/api/settings/retention", {"policy": "1"})
        self.assertEqual(code, 200, body)
        self.assertEqual(body["sweep"]["purged"], 1)
        self.assertGone(state.id)
        code, body = self.call("GET", f"/api/jobs/{state.id}")
        self.assertEqual(code, 410, body)
        self.assertEqual(body["detail"]["message"], "보관 기간(1일) 경과로 삭제")
        self.assertEqual(body["detail"]["purge_reason"], "retention:1")
        code, body = self.call("GET", "/api/data")
        self.assertEqual((body["policy"], body["retain_days"]), ("1", 1))
        self.assertNotIn("warning", body)
        code, body = self.call("PUT", "/api/settings/retention", {"policy": "never"})
        self.assertEqual(code, 200)
        self.assertTrue(body["warning"])
        code, body = self.call("GET", "/api/data")
        self.assertEqual(body["policy"], "never")
        self.assertIn("남습니다", body["warning"])

    def test_first_download_recorded_after_zip(self):
        state, _ = self.real_job()
        for row in self.review.list_rows(state.id, limit=200):
            for cell in row["cells"]:
                d = self.review.detail(state.id, cell["id"])
                if d["review_required"] and not d["blocked"]:
                    self.review.acknowledge(state.id, cell["id"], d["revision"])
        self.assertTrue(self.review.validate(state.id)["can_download"])
        self.serve()
        code, _ = self.call("GET", f"/api/jobs/{state.id}/download/file/0", raw=True)
        self.assertEqual(code, 200)
        # U1: 산출 파일이 1개이면 zip 버튼이 없으므로 개별 파일 다운로드도 첫 다운로드로 센다
        first = self.row(state.id).first_download_at
        self.assertIsNotNone(first, "개별 파일 다운로드도 첫 다운로드로 기록한다")
        self.assertIsNotNone(first.tzinfo)
        code, payload = self.call("GET", f"/api/jobs/{state.id}/download", raw=True)
        self.assertEqual(code, 200)
        self.assertTrue(payload.startswith(b"PK"))
        self.assertEqual(self.row(state.id).first_download_at, first, "첫 다운로드 시각은 바뀌지 않는다")


if __name__ == "__main__":
    unittest.main(verbosity=1)
