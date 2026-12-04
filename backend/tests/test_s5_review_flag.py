"""S5(U3 축소 범위): 작업 DB v3 — review.flags(JSON) 를 review_flag(cell_id, ord, flag) 로 정규화.

확인하는 것
 - v2 작업 DB(300행 fixture)를 올린 뒤 검수 목록(순서·내용)·review_summary·파일별 건수·우선 건수가 v2 와 같다
 - review 행은 그대로(INNER JOIN, review_summary.total 의미 유지)
 - 단계 실패 시 ROLLBACK — v2 원본(review.flags, user_version 2)이 그대로 남고, 고친 뒤 다시 열면 된다
 - 다시 돌려도 결과가 같다(멱등), 새 DB 는 단계 없이 v3
 - 오래된 SQLite(DROP COLUMN 미지원)에서는 열을 남기고 비운다
 - 실제 작업(300행, regex-dummy)을 v2 모양으로 되돌렸다가 다시 올려도 ReviewService 결과가 같다

실행: cd backend && .venv/bin/python -m tests.test_s5_review_flag
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openpyxl import Workbook  # noqa: E402

from app import config  # noqa: E402
from app.core import column_policy  # noqa: E402
from app.engines import regex_only  # noqa: E402
from app.jobs.plans import PlanStore  # noqa: E402
from app.jobs.review import ReviewService  # noqa: E402
from app.jobs.runner import JobRunner  # noqa: E402
from app.store import migrations, models  # noqa: E402
from app.store.migrations import MigrationError  # noqa: E402
from app.store.work_db import WorkDB  # noqa: E402
from tests.fixtures.make_v2_work import ROWS, make_v2_work_db  # noqa: E402

# -- v2 코드의 조회를 그대로 옮긴 기준 구현 ------------------------------- #

LEGACY_PRIORITY = ("r.flags LIKE '%residual%' OR r.flags LIKE '%split_digits%' OR r.flags LIKE '%excluded_pii%' "
                   "OR r.flags LIKE '%full_mask_missing%' OR r.flags LIKE '%kept_detection%'")


def legacy_rows(conn, *, file_idx=None, sheet=None, columns=None, must_review=False, limit=100, offset=0):
    """작업 DB v2 의 WorkDB.list_review_rows 와 같은 SQL·가공."""
    where, args = ["1=1"], []
    if file_idx is not None:
        where.append("c.file_idx = ?"); args.append(file_idx)
    if sheet:
        where.append("c.sheet = ?"); args.append(sheet)
    if columns:
        where.append(f"c.col_key IN ({','.join('?' for _ in columns)})"); args.extend(columns)
    if must_review:
        where.append("r.must_review = 1")
    key_rows = conn.execute(
        "SELECT c.file_idx, c.sheet, c.row_no FROM cell c JOIN review r ON r.cell_id = c.id "
        f"WHERE {' AND '.join(where)} GROUP BY c.file_idx, c.sheet, c.row_no "
        f"ORDER BY MAX(CASE WHEN {LEGACY_PRIORITY} THEN 2 WHEN r.must_review=1 THEN 1 ELSE 0 END) DESC, "
        "c.file_idx, c.sheet, c.row_no LIMIT ? OFFSET ?", (*args, limit, offset)).fetchall()
    if not key_rows:
        return []
    cond = " OR ".join("(c.file_idx = ? AND c.sheet = ? AND c.row_no = ?)" for _ in key_rows)
    row_args = [v for r in key_rows for v in (r["file_idx"], r["sheet"], r["row_no"])]
    cell_where = [f"({cond})"]
    if columns:
        cell_where.append(f"c.col_key IN ({','.join('?' for _ in columns)})"); row_args.extend(columns)
    if must_review:
        cell_where.append("r.must_review = 1")
    rows = conn.execute(
        "SELECT c.id, c.file_idx, c.sheet, c.row_no, c.col_index, c.col_key, p.header_guess, "
        "LENGTH(c.text) AS text_len, SUBSTR(c.text, 1, 240) AS text_preview, r.reason, r.flags, "
        "r.damage_ratio, r.must_review, "
        "(SELECT COUNT(*) FROM span s WHERE s.cell_id = c.id AND s.state='active') AS spans, "
        "(SELECT COUNT(*) FROM edit e WHERE e.cell_id = c.id) AS edits "
        "FROM cell c JOIN review r ON r.cell_id = c.id LEFT JOIN col_profile p ON p.file_idx = c.file_idx "
        " AND p.sheet = c.sheet AND p.col_key = c.col_key "
        f"WHERE {' AND '.join(cell_where)} ORDER BY c.file_idx, c.sheet, c.row_no, c.col_index", row_args).fetchall()
    grouped = {}
    for row in rows:
        key = (int(row["file_idx"]), row["sheet"], int(row["row_no"]))
        item = grouped.setdefault(key, {"file_idx": key[0], "sheet": key[1], "row_no": key[2], "cells": []})
        item["cells"].append({
            "id": int(row["id"]), "col_index": int(row["col_index"]), "col_key": row["col_key"],
            "header_guess": row["header_guess"] or "", "text_len": int(row["text_len"] or 0),
            "text_preview": row["text_preview"] or "", "spans": int(row["spans"] or 0),
            "reason": row["reason"] or "", "flags": json.loads(row["flags"] or "[]"),
            "must_review": bool(row["must_review"]), "damage_ratio": row["damage_ratio"],
            "edits": int(row["edits"] or 0),
        })
    return list(grouped.values())


def legacy_state(path: Path) -> dict:
    """v2 파일을 sqlite 로 직접 읽어 v2 코드가 내던 값을 만든다."""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return {
            "lists": {name: legacy_rows(conn, **kw) for name, kw in QUERIES.items()},
            "summary": {
                "total": conn.execute("SELECT COUNT(*) FROM review").fetchone()[0],
                "must_review": conn.execute("SELECT COUNT(*) FROM review WHERE must_review = 1").fetchone()[0],
                "edited": conn.execute("SELECT COUNT(DISTINCT cell_id) FROM edit").fetchone()[0],
            },
            "file_counts": [dict(r) for r in conn.execute(
                "SELECT c.file_idx, COUNT(*) AS total, SUM(CASE WHEN r.must_review = 1 THEN 1 ELSE 0 END) "
                "AS must_review FROM cell c JOIN review r ON r.cell_id = c.id GROUP BY c.file_idx ORDER BY c.file_idx")],
            "priority": {r[0]: r[1] for r in conn.execute(
                "SELECT c.file_idx, COUNT(*) AS n FROM cell c JOIN review r ON r.cell_id=c.id "
                f"WHERE {LEGACY_PRIORITY} GROUP BY c.file_idx")},
            "detail_flags": {r["cell_id"]: json.loads(r["flags"] or "[]")
                             for r in conn.execute("SELECT cell_id, flags FROM review")},
            "cells": conn.execute("SELECT COUNT(*) FROM cell").fetchone()[0],
        }
    finally:
        conn.close()


def current_state(db: WorkDB) -> dict:
    return {
        "lists": {name: db.list_review_rows(**kw) for name, kw in QUERIES.items()},
        "summary": {k: db.review_summary()[k] for k in ("total", "must_review", "edited")},
        "file_counts": db.review_file_counts(),
        "priority": db.priority_file_counts(),
        "detail_flags": {cid: db.cell_detail(cid)["flags"] for cid in
                         [r[0] for r in db.conn.execute("SELECT cell_id FROM review")]},
        "cells": db.conn.execute("SELECT COUNT(*) FROM cell").fetchone()[0],
    }


QUERIES = {
    "all_p0": dict(limit=1000),
    "page1": dict(limit=37, offset=0),
    "page2": dict(limit=37, offset=37),
    "page_last": dict(limit=37, offset=259),
    "file1": dict(file_idx=1, limit=500),
    "sheet": dict(file_idx=0, sheet="추가", limit=500),
    "col_c": dict(columns=["C"], limit=500),
    "must": dict(must_review=True, limit=500),
    "must_col_b": dict(must_review=True, columns=["B"], limit=500),
}


def cols(path: Path, table: str) -> list[str]:
    conn = sqlite3.connect(path)
    try:
        return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
    finally:
        conn.close()


def version(path: Path) -> int:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


class V2FixtureMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="voc-s5-", ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.path = make_v2_work_db(self.root / "work" / "20261202_101010_ab12.db")

    def tearDown(self):
        self.temp.cleanup()

    def open(self) -> WorkDB:
        db = WorkDB.open_existing(self.path)
        self.assertIsNotNone(db)
        return db

    def test_fixture_is_v2_300_rows(self):
        self.assertEqual(version(self.path), 2)
        self.assertIn("flags", cols(self.path, "review"))
        st = legacy_state(self.path)
        self.assertEqual(st["cells"], ROWS * 2)
        self.assertLess(st["summary"]["total"], st["cells"], "검수 행이 없는 칸이 있어야 INNER JOIN 을 확인한다")
        self.assertGreater(sum(st["priority"].values()), 0)
        self.assertTrue(any(len(f) >= 2 for f in st["detail_flags"].values()), "순서 확인용 다중 플래그")

    def test_upgrade_keeps_order_and_summary(self):
        before = legacy_state(self.path)
        db = self.open()
        try:
            after = current_state(db)
        finally:
            db.close()
        self.assertEqual(version(self.path), 3)
        self.assertNotIn("flags", cols(self.path, "review"))
        self.assertEqual(cols(self.path, "review_flag"), ["cell_id", "ord", "flag"])
        for name in QUERIES:
            self.assertEqual(after["lists"][name], before["lists"][name], name)
        for key in ("summary", "file_counts", "priority", "detail_flags", "cells"):
            self.assertEqual(after[key], before[key], key)
        # 플래그 조회는 인덱스를 탄다
        conn = sqlite3.connect(self.path)
        try:
            plan = " ".join(r[-1] for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT cell_id FROM review_flag WHERE flag = 'residual'"))
        finally:
            conn.close()
        self.assertIn("ix_review_flag_flag", plan)

    def test_writes_after_upgrade(self):
        db = self.open()
        try:
            cid = db.conn.execute("SELECT cell_id FROM review LIMIT 1").fetchone()[0]
            db.update_review(cid, ["low_score", "residual"], "r", 0.1, True)
            self.assertEqual(db.cell_detail(cid)["flags"], ["low_score", "residual"])
            db.update_review(cid, [], "", 0.0, False)
            self.assertEqual(db.cell_detail(cid)["flags"], [])
            missing = db.conn.execute(
                "SELECT id FROM cell WHERE id NOT IN (SELECT cell_id FROM review) LIMIT 1").fetchone()[0]
            db.update_review(missing, ["residual"], "x", 0.0)
            self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM review_flag WHERE cell_id=?", (missing,)).fetchone()[0],
                             0, "검수 행이 없는 칸에는 예전처럼 아무것도 만들지 않는다")
            db.clear_results([cid])
            self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM review_flag WHERE cell_id=?", (cid,)).fetchone()[0], 0)
        finally:
            db.close()

    def test_failure_rolls_back_and_keeps_original(self):
        conn = sqlite3.connect(self.path)
        bad = conn.execute("SELECT cell_id FROM review ORDER BY cell_id DESC LIMIT 1").fetchone()[0]
        conn.execute("UPDATE review SET flags = '{\"not\": \"a list\"}' WHERE cell_id = ?", (bad,))
        conn.commit()
        conn.close()
        before = legacy_state(self.path)
        with self.assertLogs("app.store.migrations", level="ERROR") as logs, self.assertRaises(MigrationError) as ctx:
            WorkDB.open_existing(self.path)
        self.assertEqual((ctx.exception.version, ctx.exception.failed_step), (2, 3))
        self.assertTrue(any("migration_failed" in line for line in logs.output))
        self.assertEqual(version(self.path), 2, "실패한 단계는 ROLLBACK")
        self.assertIn("flags", cols(self.path, "review"))
        conn = sqlite3.connect(self.path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM review_flag").fetchone()[0], 0)
        finally:
            conn.close()
        self.assertEqual(legacy_state(self.path), before, "v2 원본 데이터가 그대로 남는다")

        # 고친 뒤 다시 열면 올라간다
        conn = sqlite3.connect(self.path)
        conn.execute("UPDATE review SET flags = '[\"residual\"]' WHERE cell_id = ?", (bad,))
        conn.commit()
        conn.close()
        fixed = legacy_state(self.path)
        db = self.open()
        try:
            self.assertEqual(current_state(db)["lists"], fixed["lists"])
        finally:
            db.close()
        self.assertEqual(version(self.path), 3)

    def test_rerun_is_idempotent(self):
        db = self.open()
        db.close()
        conn = sqlite3.connect(self.path)
        try:
            first = sorted(conn.execute("SELECT * FROM review_flag").fetchall())
            migrations.apply_steps(conn, migrations.WORK_STEPS, 0, "작업 DB")
            self.assertEqual(sorted(conn.execute("SELECT * FROM review_flag").fetchall()), first)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 3)
        finally:
            conn.close()

    def test_old_sqlite_keeps_column_but_clears_it(self):
        before = legacy_state(self.path)
        with mock.patch.object(migrations, "DROP_COLUMN_SQLITE", (99, 0, 0)):
            db = self.open()
        try:
            self.assertIn("flags", cols(self.path, "review"))
            self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM review WHERE flags IS NOT NULL").fetchone()[0], 0)
            after = current_state(db)
            self.assertEqual(after["lists"], before["lists"])
            self.assertEqual(after["summary"], before["summary"])
        finally:
            db.close()

    def test_old_sqlite_rerun_keeps_migrated_flags(self):
        """구형 SQLite 폴백으로 옮긴 뒤 단계가 다시 돌아도(flags 열이 NULL) 플래그를 지우지 않는다."""
        with mock.patch.object(migrations, "DROP_COLUMN_SQLITE", (99, 0, 0)):
            db = self.open()
        db.close()
        conn = sqlite3.connect(self.path)
        try:
            first = sorted(conn.execute("SELECT * FROM review_flag").fetchall())
            self.assertTrue(first)
            conn.execute("PRAGMA user_version = 2")
            conn.commit()
            with mock.patch.object(migrations, "DROP_COLUMN_SQLITE", (99, 0, 0)):
                migrations.apply_steps(conn, migrations.WORK_STEPS, 2, "작업 DB")
            self.assertEqual(sorted(conn.execute("SELECT * FROM review_flag").fetchall()), first)
        finally:
            conn.close()

    def test_new_db_is_v3_without_steps(self):
        path = self.root / "work" / "20261202_101010_cd34.db"
        db = WorkDB(path)
        db.close()
        self.assertEqual(version(path), 3)
        self.assertNotIn("flags", cols(path, "review"))
        self.assertIn("flag", cols(path, "review_flag"))


class RealJobRoundTripTests(unittest.TestCase):
    """실제 작업(300행) 결과를 v2 모양으로 되돌렸다가 다시 올려도 검수 서비스 결과가 같다."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="voc-s5-job-", ignore_cleanup_errors=True)
        root = Path(self.temp.name)
        paths = config.Paths()
        paths.data = root / "data"
        paths.uploads = paths.data / "uploads"
        paths.work = paths.data / "work"
        paths.outputs = paths.data / "outputs"
        paths.app_db = paths.data / "app.db"
        paths.models = root / "empty_models"
        paths.ensure()
        self.paths = paths
        self.session = models.make_session_factory(paths.app_db_url)

    def tearDown(self):
        self.session.kw["bind"].dispose()
        self.temp.cleanup()

    def test_300_row_job(self):
        src = self.paths.uploads / "s5.xlsx"
        wb = Workbook(); ws = wb.active; ws.title = "접수"
        ws.append(["APLCNT_NM", "TELNO", "QSTN_CN", "PRCS_STTS"])
        for i in range(ROWS):
            body = (f"합성 {i}번 문의. 연락 010-1234-{i:04d}" if i % 3 else
                    f"합성 {i}번 주민 900101 - 1234567 남김" if i % 2 else f"합성 {i}번 문의입니다")
            ws.append([f"김가{chr(0xac00 + i % 50)}", f"010-1234-{i:04d}", body, "접수"])
        wb.save(src); wb.close()
        runner = JobRunner(self.paths, self.session, lambda _: regex_only.Engine())
        plan = PlanStore().create([(src, src.name)])
        job = runner.create([(src, src.name)], column_actions=column_policy.resolve(plan.groups, []))
        deadline = time.monotonic() + 60
        while job.status in ("queued", "running") and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(job.status, "done", job.error)

        review = ReviewService(self.paths, runner)

        def observe():
            rows = review.list_rows(job.id, limit=2000)
            pages = [review.list_rows(job.id, limit=50, offset=o) for o in range(0, 400, 50)]
            s = review.summary(job.id)
            return rows, pages, {k: s[k] for k in ("total", "must_review", "edited", "files", "layout")}

        before = observe()
        self.assertGreater(before[2]["total"], 0)
        self.assertTrue(any(c["flags"] for r in before[0] for c in r["cells"]))

        # v2 모양으로 되돌린다: review.flags(JSON) 를 채우고 review_flag 를 지운 뒤 user_version 2
        path = self.paths.work / f"{job.id}.db"
        backup = path.with_name(path.name + ".v3copy")
        shutil.copy2(path, backup)
        conn = sqlite3.connect(path)
        try:
            conn.execute("ALTER TABLE review ADD COLUMN flags TEXT")
            for (cid,) in conn.execute("SELECT cell_id FROM review").fetchall():
                flags = [r[0] for r in conn.execute(
                    "SELECT flag FROM review_flag WHERE cell_id=? ORDER BY ord", (cid,))]
                conn.execute("UPDATE review SET flags=? WHERE cell_id=?", (json.dumps(flags), cid))
            conn.execute("DROP TABLE review_flag")
            conn.execute("PRAGMA user_version = 2")
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(version(path), 2)

        after = observe()  # 다시 열 때 v3 로 올라간다
        self.assertEqual(version(path), 3)
        self.assertEqual(after, before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
