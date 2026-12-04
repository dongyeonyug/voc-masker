"""실제 모델 팀 vendor 코드로 격리 로더와 후처리 계약을 검사한다(가중치 없이).

vendor 파일은 저장소에 올리지 않는다(U5). 다섯 파일이 든 디렉터리를
VOCMASK_OFFICE_VENDOR 로 알려주면 실행하고, 없으면 사유를 출력하고 skip 한다.

실행:  cd backend && VOCMASK_OFFICE_VENDOR=/path/to/vendor python -m tests.test_office_vendor_real
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.engines.base import PII_TYPES, Span, sanitize
from app.engines.isolation import OFFICE_MODULES, VendorIsolation

ROOT = Path(__file__).resolve().parents[2]
OFFICE_DIR = ROOT / "models" / "office-bert"
VENDOR_ENV = "VOCMASK_OFFICE_VENDOR"


def vendor_dir() -> Path | None:
    raw = os.environ.get(VENDOR_ENV, "").strip()
    if not raw:
        return None
    path = Path(raw)
    return path if path.is_dir() else None


class OfficeVendorRealTest(unittest.TestCase):
    def setUp(self):
        vdir = vendor_dir()
        if vdir is None:
            reason = f"{VENDOR_ENV} 가 설정되지 않았거나 디렉터리가 아닙니다 — 실제 vendor 테스트 건너뜀"
            print(f"\n[SKIP] {reason}", file=sys.stderr)
            self.skipTest(reason)
        self.vdir = vdir
        self.env = dict(os.environ)  # vendor engine.py 가 import 시 환경변수를 바꾼다
        self.before = {n: sys.modules.get(n) for n in OFFICE_MODULES}
        self.assertNotIn("torch", sys.modules)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env)

    def test_real_postprocessing_contract_without_torch(self):
        iso = VendorIsolation(self.vdir)
        mods = iso.load()
        self.assertEqual({n: sys.modules.get(n) for n in OFFICE_MODULES}, self.before)
        params = json.loads((OFFICE_DIR / "engine.json").read_text(encoding="utf-8"))["params"]

        Office = mods["variants"].Office
        VSpan = mods["engine"].Span
        office = Office.__new__(Office)  # __init__(torch import)을 우회한다
        office.type_thresholds = params["type_thresholds"]
        office.model_min_score = params["model_min_score"]

        text = ("😀 민원인: 홍길동 입니다. 연락처 010-1234-5678, 메일 hong.gd@example.com "
                "승차권번호 12345-6789-01234-56 , 3호차 12A석 이용")
        name_at = text.index("홍길동")
        fixed = [
            VSpan(name_at, name_at + 3, "name", 0.97, "model"),
            VSpan(0, 1, "name", 0.10, "model"),            # 임계값 미만 → 버려져야 한다
            VSpan(text.index("010"), text.index("010") + 13, "phone", 0.9, "model"),
        ]
        office.model_spans = lambda t: list(fixed)

        # 별칭 없이 탐지하면 지연 import 가 실패해야 한다(격리가 실제로 필요하다는 고정)
        if "office_detection" not in sys.modules:
            with self.assertRaises(ImportError):
                office.detect(text)

        with iso.active():
            spans = office.detect(text)
        self.assertEqual({n: sys.modules.get(n) for n in OFFICE_MODULES}, self.before)

        found = {(text[s.start:s.end], s.type) for s in spans}
        self.assertIn(("홍길동", "name"), found)
        self.assertIn(("010-1234-5678", "phone"), found)
        self.assertIn(("hong.gd@example.com", "email"), found)
        self.assertIn(("12345-6789-01234-56", "ticket_no"), found)
        self.assertIn(("3호차 12A석", "seat_no"), found)
        self.assertNotIn(("😀", "name"), found)
        for s in spans:
            self.assertTrue(0 <= s.start < s.end <= len(text), s)
            self.assertIn(s.type, PII_TYPES)

        # 어댑터 변환 경로(길이 맞춤, score 클램프, source 제거)를 실제 vendor 결과로 확인
        spec = importlib.util.spec_from_file_location("real_office_adapter", OFFICE_DIR / "adapter.py")
        adapter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(adapter)
        eng = adapter.Engine(str(self.vdir.parent), dict(params, vendor_dir=str(self.vdir)))
        eng._iso, eng._office = iso, office  # 가중치가 없으므로 이미 만든 Office 를 넣는다
        texts = ["", text, "개인정보 없는 문장"]
        out = eng.detect(texts)
        self.assertEqual(len(out), 3)
        self.assertEqual(out[0], [])
        self.assertEqual({(text[s.start:s.end], s.type) for s in out[1]}, found)
        for s in out[1]:
            self.assertIs(type(s), Span)
            self.assertTrue(0.0 <= s.score <= 1.0)
        self.assertEqual(sanitize(texts, out, PII_TYPES, engine_name="office-bert"), out)

        self.assertNotIn("torch", sys.modules)
        self.assertEqual({n: sys.modules.get(n) for n in OFFICE_MODULES}, self.before)


if __name__ == "__main__":
    unittest.main()
