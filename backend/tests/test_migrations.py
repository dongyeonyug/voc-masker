"""S1 스키마 버전과 마이그레이션 테스트.

실행: cd backend && .venv/bin/python -m tests.test_migrations
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy.exc import StatementError  # noqa: E402

from app import config  # noqa: E402
from app.store import migrations, models  # noqa: E402
from app.store.migrations import FutureSchemaError, MigrationError, Step  # noqa: E402
from app.store.work_db import WorkDB  # noqa: E402
from tests.fixtures import make_v080  # noqa: E402

KST = timezone(timedelta(hours=9))


def user_version(path: Path) -> int:
    conn = sqlite3.connect(path)
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()


def columns(path: Path, table: str) -> set[str]:
    conn = sqlite3.connect(path)
    try:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    finally:
        conn.close()


def snapshot(path: Path) -> tuple:
    """스키마와 모든 행. 두 번 실행 비교용."""
    conn = sqlite3.connect(path)
    try:
        schema = sorted(conn.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
        ).fetchall(), key=lambda r: (r[0], r[1]))
        tables = [r[1] for r in schema if r[0] == "table"]
        rows = {t: sorted(conn.execute(f'SELECT * FROM "{t}"').fetchall(), key=repr) for t in tables}
        return schema, rows, int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()


V2_COLUMNS = {name for name, _ in migrations.JOB_V2_COLUMNS}


def spy_steps(steps):
    calls: list[int] = []

    def wrap(step):
        def run(conn):
            calls.append(step.version)
            step.apply(conn)
        return Step(step.version, step.name, run)

    return [wrap(s) for s in steps], calls


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="voc_mig_", ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.app_db = self.root / "data" / "app.db"

    def tearDown(self):
        self.temp.cleanup()

    def url(self) -> str:
        return f"sqlite:///{self.app_db}"

    # -- app.db -------------------------------------------------------- #

    def test_v080_upgrade_preserves_data(self):
        make_v080.make_app_db(self.app_db)
        self.assertEqual(user_version(self.app_db), 0)

        sf = models.make_session_factory(self.url())

        self.assertEqual(user_version(self.app_db), migrations.APP_LATEST)
        self.assertEqual(migrations.APP_LATEST, 3)
        self.assertTrue(V2_COLUMNS <= columns(self.app_db, "job"))
        self.assertFalse(migrations.app_backup_path(self.app_db, 0).exists(), "성공하면 백업을 지운다")
        with sf() as s:
            done = s.get(models.Job, make_v080.DONE_JOB)
            purged = s.get(models.Job, make_v080.PURGED_JOB)
            self.assertEqual(done.status, "done")
            self.assertEqual(done.cell_count, 20)
            self.assertEqual(done.error, "E_LEGACY", "S4: 알 수 없는 오류 문구는 코드로")
            self.assertEqual(done.created_at, datetime(2026, 11, 1, tzinfo=timezone.utc))
            self.assertEqual(done.finished_at, datetime(2026, 11, 1, 0, 5, tzinfo=timezone.utc))
            self.assertEqual([f.filename for f in done.files], ["file#0"])
            self.assertEqual([f.out_name for f in done.files], ["file#0"])
            self.assertEqual([(st.type, st.count) for st in done.stats], [("name", 4)])
            self.assertTrue(done.legacy and purged.legacy, "0.8.0 작업은 legacy")
            self.assertEqual(done.purge_state, "none")
            self.assertEqual(purged.purge_state, "purged")
            self.assertEqual(purged.purged_at, datetime(2026, 10, 8, tzinfo=timezone.utc))
            self.assertEqual((done.total_cells, done.done_cells, done.purge_attempts), (0, 0, 0))
            self.assertFalse(done.resumable)
            self.assertIsNone(done.last_activity_at)
            self.assertEqual(s.get(models.Setting, "retention_days").value, "7")
            self.assertEqual(s.query(models.Audit).count(), 1)
            # B5: job_upload 는 생기지만 0.8.0 업로드 이름은 옮기지 않는다
            self.assertEqual(s.query(models.JobUpload).count(), 0)
            # 새 작업을 쓸 수 있다
            s.add(models.Job(id="20261202_101010_ef56"))
            s.add(models.JobUpload(job_id="20261202_101010_ef56", upload_name="20261202_0.xlsx"))
            s.commit()
            new = s.get(models.Job, "20261202_101010_ef56")
            self.assertFalse(new.legacy)
            self.assertEqual(new.purge_state, "none")
        self.assertEqual(columns(self.app_db, "job_upload"), {"job_id", "upload_name"})

    def test_rerun_is_idempotent(self):
        make_v080.make_app_db(self.app_db)
        models.make_session_factory(self.url())
        first = snapshot(self.app_db)
        spied, calls = spy_steps(migrations.APP_STEPS)
        with mock.patch.object(migrations, "APP_STEPS", spied):
            models.make_session_factory(self.url())
        self.assertEqual(calls, [], "최신 버전이면 단계를 다시 실행하지 않는다")
        self.assertEqual(snapshot(self.app_db), first)

        # 단계 자체를 다시 돌려도(멱등 ALTER) 결과가 같다
        conn = sqlite3.connect(self.app_db)
        try:
            migrations.apply_steps(conn, migrations.APP_STEPS, 0, "app.db")
        finally:
            conn.close()
        self.assertEqual(snapshot(self.app_db), first)

    def test_new_db_does_not_run_steps(self):
        spied, calls = spy_steps(migrations.APP_STEPS)
        with mock.patch.object(migrations, "APP_STEPS", spied):
            self.app_db.parent.mkdir(parents=True)
            sf = models.make_session_factory(self.url())
        self.assertEqual(calls, [])
        self.assertEqual(user_version(self.app_db), 3)
        self.assertTrue(V2_COLUMNS <= columns(self.app_db, "job"))
        self.assertFalse(any(self.app_db.parent.glob("app.db.bak-*")))
        with sf() as s:
            self.assertEqual(s.query(models.Job).count(), 0)

        work_spied, work_calls = spy_steps(migrations.WORK_STEPS)
        with mock.patch.object(migrations, "WORK_STEPS", work_spied):
            db = WorkDB(self.root / "work" / "20261202_101010_ab12.db")
            db.conn.close()
        self.assertEqual(work_calls, [])
        self.assertEqual(user_version(db.path), migrations.WORK_LATEST)
        self.assertIn("detection_status", columns(db.path, "cell"))

    def test_future_version_rejected(self):
        make_v080.make_app_db(self.app_db)
        conn = sqlite3.connect(self.app_db)
        conn.execute("PRAGMA user_version = 99")
        conn.close()
        before = snapshot(self.app_db)
        with self.assertRaises(FutureSchemaError) as ctx:
            models.make_session_factory(self.url())
        self.assertEqual(ctx.exception.code, "E_SCHEMA_FUTURE")
        self.assertEqual(snapshot(self.app_db), before, "미래 버전 DB 는 건드리지 않는다")

        work = make_v080.make_work_db(self.root / "work" / "20261101_090000_ab12.db")
        conn = sqlite3.connect(work)
        conn.execute("PRAGMA user_version = 99")
        conn.close()
        with self.assertRaises(FutureSchemaError) as ctx:
            WorkDB.open_existing(work)
        self.assertIn("새 버전에서 만든 작업", str(ctx.exception))
        with self.assertRaises(FutureSchemaError):
            WorkDB(work)
        self.assertNotIn("job_state", str(snapshot(work)))

    def test_failure_in_later_step_keeps_prior_version_and_reports(self):
        make_v080.make_app_db(self.app_db)
        paths = config.Paths()
        paths.data = self.app_db.parent
        paths.uploads = paths.data / "uploads"
        paths.work = paths.data / "work"
        paths.outputs = paths.data / "outputs"
        paths.app_db = self.app_db

        def boom(conn):
            conn.execute("ALTER TABLE job ADD COLUMN v3_probe TEXT")
            raise RuntimeError("주입한 실패")

        steps = list(migrations.APP_STEPS) + [Step(4, "injected", boom)]
        previous = config.PATHS
        config.PATHS = paths
        try:
            from app.main import create_app
            with mock.patch.object(migrations, "APP_STEPS", steps), \
                    self.assertLogs("app.store.migrations", level="ERROR") as logs:
                app = create_app()
        finally:
            config.PATHS = previous

        self.assertTrue(any("migration_failed" in line for line in logs.output))
        self.assertEqual(user_version(self.app_db), 3, "v3 까지는 커밋되고 v4 는 롤백된다")
        cols = columns(self.app_db, "job")
        self.assertTrue(V2_COLUMNS <= cols)
        self.assertNotIn("v3_probe", cols)
        self.assertTrue(migrations.app_backup_path(self.app_db, 0).exists(), "실패하면 백업을 남긴다")
        self.assertEqual(user_version(migrations.app_backup_path(self.app_db, 0)), 0)
        problems = app.state.startup_problems
        self.assertTrue(any(p.startswith(MigrationError.code) for p in problems), problems)
        # 쓰기는 거부하고 읽기는 된다
        with app.state.session_factory() as s:
            self.assertEqual(s.query(models.Job).count(), 2)
            s.add(models.Setting(key="x", value="y"))
            with self.assertRaises(Exception):
                s.commit()

        # 같은 실패를 migrate_app_db 로 직접 확인한다
        with self.assertRaises(MigrationError) as ctx:
            migrations.migrate_app_db(self.app_db, steps)
        self.assertEqual((ctx.exception.version, ctx.exception.failed_step), (3, 4))
        self.assertEqual(user_version(self.app_db), 3)

    def test_partial_upgrade_columns_exist_version_zero(self):
        make_v080.make_app_db(self.app_db)
        conn = sqlite3.connect(self.app_db)
        conn.execute("ALTER TABLE job ADD COLUMN phase VARCHAR(16)")
        conn.execute("ALTER TABLE job ADD COLUMN legacy BOOLEAN NOT NULL DEFAULT 0")
        conn.execute(migrations.JOB_UPLOAD_DDL)
        conn.commit()
        conn.close()
        self.assertEqual(user_version(self.app_db), 0)

        sf = models.make_session_factory(self.url())
        self.assertEqual(user_version(self.app_db), 3)
        self.assertTrue(V2_COLUMNS <= columns(self.app_db, "job"))
        with sf() as s:
            self.assertEqual(s.query(models.Job).count(), 2)
            self.assertEqual(s.get(models.Job, make_v080.PURGED_JOB).purge_state, "purged")

    # -- 작업 DB ------------------------------------------------------- #

    def test_open_existing_missing_returns_none_and_creates_nothing(self):
        missing = self.root / "work" / "20261202_101010_zz99.db"
        self.assertIsNone(WorkDB.open_existing(missing))
        self.assertFalse(missing.exists())
        self.assertFalse(missing.parent.exists())

        empty = self.root / "empty.db"
        empty.write_bytes(b"")
        self.assertIsNone(WorkDB.open_existing(empty))
        self.assertEqual(empty.stat().st_size, 0)

    def test_open_existing_upgrades_v080_work_db(self):
        path = make_v080.make_work_db(self.root / "work" / "20261101_090000_ab12.db")
        conn = sqlite3.connect(path)
        conn.execute("ALTER TABLE review DROP COLUMN must_review")
        conn.commit()
        conn.close()

        db = WorkDB.open_existing(path)
        self.assertIsNotNone(db)
        try:
            self.assertEqual(user_version(path), migrations.WORK_LATEST)
            self.assertIn("must_review", columns(path, "review"))
            row = db.conn.execute("SELECT text, detection_status FROM cell WHERE id = 1").fetchone()
            self.assertEqual(row["text"], "홍길동 010-1234-5678")
            self.assertEqual(db.get_meta("engine"), "dummy")
        finally:
            db.conn.close()
        again = WorkDB.open_existing(path)
        again.conn.close()
        self.assertEqual(user_version(path), migrations.WORK_LATEST)

    # -- UTCDateTime --------------------------------------------------- #

    def test_utc_datetime_round_trip(self):
        self.app_db.parent.mkdir(parents=True)
        sf = models.make_session_factory(self.url())
        kst = datetime(2026, 12, 2, 18, 30, tzinfo=KST)
        with sf() as s:
            s.add(models.Job(id="20261202_183000_aa11", created_at=kst, last_activity_at=kst,
                             first_download_at=kst, finished_at=kst, purged_at=kst))
            s.commit()
        with sf() as s:
            job = s.get(models.Job, "20261202_183000_aa11")
            for value in (job.created_at, job.last_activity_at, job.first_download_at,
                          job.finished_at, job.purged_at):
                self.assertEqual(value.utcoffset(), timedelta(0))
                self.assertEqual(value, kst)
                self.assertEqual(value.hour, 9)
        conn = sqlite3.connect(self.app_db)
        stored = conn.execute("SELECT created_at FROM job").fetchone()[0]
        conn.close()
        self.assertEqual(stored, "2026-12-02 09:30:00.000000", "저장 형식은 기존 DateTime 과 같다")

        with self.assertRaises(ValueError):
            models.UTCDateTime().process_bind_param(datetime(2026, 12, 2, 9, 30), None)
        with sf() as s:
            s.add(models.Job(id="20261202_183000_bb22", last_activity_at=datetime(2026, 12, 2)))
            with self.assertRaises(StatementError) as ctx:
                s.commit()
            self.assertIsInstance(ctx.exception.orig, ValueError)


if __name__ == "__main__":
    unittest.main(verbosity=2)
