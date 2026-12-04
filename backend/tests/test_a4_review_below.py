"""A4: 유형별 확신도 검수 기준(review_below)과 verify_cell 시그니처.

U10: 기본값은 기존 0.60 동작이다. engine.json params 에 review_below 가 있을 때만 기준표를 쓴다.

실행: cd backend && .venv/bin/python -m tests.test_a4_review_below
"""
from __future__ import annotations

import json
import random
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openpyxl import Workbook  # noqa: E402

from app import config  # noqa: E402
from app.core import column_policy, verify  # noqa: E402
from app.engines import regex_only  # noqa: E402
from app.engines.base import REVIEW_MARGIN, Span, review_below_table  # noqa: E402
from app.engines.registry import Registry  # noqa: E402
from app.jobs import safety  # noqa: E402
from app.jobs.plans import PlanStore  # noqa: E402
from app.jobs.review import ReviewService  # noqa: E402
from app.jobs.runner import JobRunner  # noqa: E402
from app.store import models  # noqa: E402
from app.store.work_db import WorkDB  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
OFFICE_JSON = ROOT / "models" / "office-bert" / "engine.json"
TEXT = "연락처 남겼습니다 감사합니다"


def low(span_scores, review_below=None) -> bool:
    v = verify.verify_cell(TEXT, TEXT, span_count=len(span_scores), damage_ratio=0.0,
                           span_scores=span_scores, review_below=review_below)
    return verify.FLAG_LOW_SCORE in v.flags


class VerifyBoundaryTests(unittest.TestCase):
    def test_default_none_keeps_060(self):
        self.assertFalse(low([("phone", 0.60)]), "같은 값이면 플래그 없음")
        self.assertTrue(low([("phone", 0.599)]), "0.001 낮으면 플래그")
        self.assertFalse(low([]), "span 이 없으면 확신도 플래그 없음")

    def test_table_boundary(self):
        table = {"phone": 0.45, "address": 0.95}
        self.assertFalse(low([("phone", 0.45)], table))
        self.assertTrue(low([("phone", 0.449)], table))
        self.assertFalse(low([("address", 0.95)], table))
        self.assertTrue(low([("address", 0.949)], table))
        # 표에 없는 유형은 0.60
        self.assertFalse(low([("name", 0.60)], table))
        self.assertTrue(low([("name", 0.599)], table))
        # 한 span 이라도 낮으면 플래그
        self.assertTrue(low([("phone", 0.99), ("address", 0.90)], table))

    def test_none_matches_old_min_score_rule(self):
        """review_below=None 은 예전 `min(score) < 0.60` 과 모든 경우에 같다(regex-dummy 결과 불변)."""
        rnd = random.Random(7)
        types = ("name", "phone", "rrn", "email")
        for _ in range(2000):
            spans = [(rnd.choice(types), round(rnd.random(), 3)) for _ in range(rnd.randint(0, 4))]
            old = min((s for _, s in spans), default=None)
            expected = old is not None and old < 0.60
            self.assertEqual(low(spans), expected, spans)

    def test_old_keyword_removed(self):
        with self.assertRaises(TypeError):
            verify.verify_cell(TEXT, TEXT, span_count=0, damage_ratio=0.0, min_score=0.1)


class TableTests(unittest.TestCase):
    def test_absent_is_none(self):
        self.assertIsNone(review_below_table({}))
        self.assertIsNone(review_below_table(None))
        self.assertIsNone(review_below_table({"type_thresholds": {"phone": 0.35}}))

    def test_office_bert_default_is_none(self):
        """U10: 현재 engine.json 에는 review_below 가 없어 office-bert 도 기존 0.60 을 쓴다."""
        params = json.loads(OFFICE_JSON.read_text(encoding="utf-8"))["params"]
        self.assertNotIn("review_below", params)
        self.assertIsNone(review_below_table(params))

    def test_auto_formula(self):
        params = json.loads(OFFICE_JSON.read_text(encoding="utf-8"))["params"]
        table = review_below_table({**params, "review_below": "auto"})
        self.assertEqual(REVIEW_MARGIN, 0.10)
        self.assertEqual(table["phone"], 0.45)
        self.assertEqual(table["member_no"], 0.45)
        self.assertEqual(table["birth"], 0.6)
        for typ in ("address", "rrn", "card_no"):
            self.assertEqual(table[typ], 0.95)
        for typ, thr in params["type_thresholds"].items():
            self.assertEqual(table[typ], round(min(thr + 0.10, (thr + 1) / 2), 4))
        # 계산값과 정확히 같은 확신도는 플래그하지 않는다(부동소수 오차 없음)
        self.assertFalse(low([("phone", 0.45)], table))
        self.assertTrue(low([("phone", 0.449)], table))

    def test_explicit_overrides_and_invalid_dropped(self):
        table = review_below_table({
            "type_thresholds": {"phone": 0.35, "name": 0.7},
            "review_below": {"phone": 0.5, "rrn": 1.5, "email": "x", "card_no": True},
        })
        self.assertEqual(table, {"phone": 0.5, "name": 0.8})
        self.assertIsNone(review_below_table({"review_below": [0.5]}))


class EngineMetaTests(unittest.TestCase):
    def test_regex_dummy_describe_unchanged(self):
        info = regex_only.Engine().describe()
        self.assertEqual(set(info), {"name", "version", "types", "spec"})

    def test_registry_sets_table_and_hides_key_from_adapter(self):
        with tempfile.TemporaryDirectory(prefix="voc-a4-", ignore_cleanup_errors=True) as tmp:
            folder = Path(tmp) / "spy"
            folder.mkdir()
            (folder / "engine.json").write_text(json.dumps({
                "name": "spy", "version": "1", "adapter": "custom", "types": ["phone", "name"],
                "params": {"type_thresholds": {"phone": 0.35}, "review_below": {"name": 0.75}},
            }), encoding="utf-8")
            (folder / "adapter.py").write_text(
                "from app.engines.base import MaskingEngine\n"
                "class Engine(MaskingEngine):\n"
                "    def __init__(self, model_dir, params):\n"
                "        self.params = params\n"
                "    def detect(self, texts):\n"
                "        return [[] for _ in texts]\n", encoding="utf-8")
            reg = Registry(Path(tmp))
            reg.scan()
            engine = reg.get("spy").load()
            self.assertNotIn("review_below", engine.params, "모델 생성자로 넘기지 않는다")
            self.assertIn("type_thresholds", engine.params)
            self.assertEqual(engine.review_below, {"phone": 0.45, "name": 0.75})
            self.assertEqual(engine.describe()["review_below"], {"phone": 0.45, "name": 0.75})
            # 더미 엔진은 기준표가 없다
            self.assertIsNone(reg.get("regex-dummy").load().review_below)


# -- 작업 단위: 기준표 저장과 재시작 ------------------------------------- #


class ScoredEngine(regex_only.Engine):
    """regex-dummy 탐지 결과에 정해진 확신도를 붙인다."""

    def __init__(self, score: float, review_below=None, cancel_after: int | None = None, runner=None):
        super().__init__()
        self.score = score
        self.review_below = review_below
        self.cancel_after = cancel_after
        self.runner = runner
        self.calls = 0

    def detect(self, texts):
        out = [[Span(s.start, s.end, s.type, self.score) for s in spans] for spans in super().detect(texts)]
        self.calls += 1
        if self.cancel_after is not None and self.calls >= self.cancel_after:
            for st in list(self.runner.jobs.values()):
                st.cancel.set()
        return out


class JobLevelTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="voc-a4-job-", ignore_cleanup_errors=True)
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

    def sample(self, rows=6):
        path = self.paths.uploads / f"s{datetime.now().strftime('%H%M%S%f')}.xlsx"
        wb = Workbook(); ws = wb.active; ws.title = "접수"
        ws.append(["번호", "QSTN_CN"])
        for i in range(rows):
            ws.append([i, f"합성 테스트 {i}번 문의입니다. 연락은 010-1234-{i:04d} 번호로 주세요."])
        wb.save(path); wb.close()
        return path

    def run_job(self, engine_getter, rows=6):
        runner = JobRunner(self.paths, self.session, engine_getter)
        src = self.sample(rows)
        plan = PlanStore().create([(src, src.name)])
        actions = column_policy.resolve(plan.groups, [])
        state = runner.create([(src, src.name)], column_actions=actions)
        deadline = time.monotonic() + 30
        while state.status in ("queued", "running") and time.monotonic() < deadline:
            time.sleep(.01)
        return runner, state

    def flags_of(self, job_id):
        db = WorkDB.open_existing(self.paths.work / f"{job_id}.db")
        try:
            rows = db.conn.execute("SELECT c.col_key, r.cell_id FROM cell c JOIN review r ON r.cell_id=c.id").fetchall()
            out = {}
            for row in rows:
                if row["col_key"] == "B":
                    out[row["cell_id"]] = db.cell_detail(row["cell_id"])["flags"]
            return out, db.get_meta("engine")
        finally:
            db.close()

    def low_count(self, job_id):
        flags, meta = self.flags_of(job_id)
        self.assertTrue(flags)
        return sum(verify.FLAG_LOW_SCORE in f for f in flags.values()), len(flags), meta

    def test_regex_dummy_meta_has_no_table(self):
        _, state = self.run_job(lambda _: regex_only.Engine())
        self.assertEqual(state.status, "done", state.error)
        n, total, meta = self.low_count(state.id)
        self.assertEqual(n, 0)
        self.assertNotIn("review_below", meta)

    def test_default_none_flags_045(self):
        _, state = self.run_job(lambda _: ScoredEngine(0.45))
        self.assertEqual(state.status, "done", state.error)
        n, total, meta = self.low_count(state.id)
        self.assertEqual(n, total, "기준표가 없으면 0.45 는 0.60 보다 낮아 모두 플래그")
        self.assertNotIn("review_below", meta)

    def test_table_boundary_in_job(self):
        _, same = self.run_job(lambda _: ScoredEngine(0.45, {"phone": 0.45}))
        self.assertEqual(same.status, "done", same.error)
        n, _, meta = self.low_count(same.id)
        self.assertEqual(n, 0, "같은 값이면 플래그 없음")
        self.assertEqual(meta["review_below"], {"phone": 0.45})

        _, lower = self.run_job(lambda _: ScoredEngine(0.449, {"phone": 0.45}))
        n, total, _ = self.low_count(lower.id)
        self.assertEqual(n, total, "0.001 낮으면 플래그")

    def test_resume_keeps_stored_table(self):
        holder = {}

        def first(_):
            return ScoredEngine(0.45, {"phone": 0.45}, cancel_after=1, runner=holder["runner"])

        runner = JobRunner(self.paths, self.session, first)
        holder["runner"] = runner
        src = self.sample(rows=120)
        plan = PlanStore().create([(src, src.name)])
        state = runner.create([(src, src.name)], column_actions=column_policy.resolve(plan.groups, []))
        deadline = time.monotonic() + 30
        while state.status in ("queued", "running") and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(state.status, "cancelled", state.error)
        self.assertLess(state.done_cells, state.total_cells)

        # 재시작: 같은 이름의 엔진이 이번에는 기준표 없이(0.60) 올라온다
        runner2 = JobRunner(self.paths, self.session, lambda _: ScoredEngine(0.45, None))
        state2 = runner2.get(state.id)
        self.assertTrue(runner2.resume(state.id))
        deadline = time.monotonic() + 30
        while state2.status in ("queued", "running") and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(state2.status, "done", state2.error)
        n, total, meta = self.low_count(state.id)
        self.assertEqual(meta["review_below"], {"phone": 0.45}, "처음 저장한 기준표를 유지한다")
        self.assertEqual(n, 0, "재개 뒤에도 같은 기준(0.45)으로 판정한다")

        # 검수 서비스(재계산 경로)도 저장된 기준표를 쓴다
        review = ReviewService(self.paths, runner2)
        some = next(iter(self.flags_of(state.id)[0]))
        self.assertNotIn(verify.FLAG_LOW_SCORE, review.detail(state.id, some)["flags"])
        db = WorkDB.open_existing(self.paths.work / f"{state.id}.db")
        try:
            self.assertEqual(safety.review_below_of(db), {"phone": 0.45})
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
