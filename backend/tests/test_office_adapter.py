"""사무용 어댑터(models/office-bert)와 격리 로더를 스텁 vendor 로 검사한다.

실행:  cd backend && python -m tests.test_office_adapter
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.engines.base import PII_TYPES, Span, sanitize
from app.engines.isolation import OFFICE_MODULES, VendorIsolation
from app.engines.registry import Registry

ROOT = Path(__file__).resolve().parents[2]
OFFICE_DIR = ROOT / "models" / "office-bert"
STUB_VENDOR = Path(__file__).resolve().parent / "fixtures" / "office_stub_vendor"


def load_adapter_module():
    spec = importlib.util.spec_from_file_location("test_office_bert_adapter", OFFICE_DIR / "adapter.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ADAPTER = load_adapter_module()


def office_params() -> dict:
    return json.loads((OFFICE_DIR / "engine.json").read_text(encoding="utf-8"))["params"]


def snapshot() -> dict:
    return {n: sys.modules.get(n) for n in OFFICE_MODULES}


class OfficeAdapterTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="voc-office-", ignore_cleanup_errors=True)
        self.model_dir = Path(self.temp.name)
        self.before = snapshot()

    def tearDown(self):
        self.temp.cleanup()
        # 어떤 테스트도 맨 이름 모듈을 남기거나 바꾸면 안 된다
        self.assertEqual(self.before, snapshot())

    def make(self, **extra):
        params = {"vendor_dir": str(STUB_VENDOR), "threads": 2, "type_thresholds": {}}
        params.update(extra)
        return ADAPTER.Engine(str(self.model_dir), params)

    # (a) -------------------------------------------------------------- #
    def test_a_fake_bare_modules_are_preserved(self):
        fakes = {n: types.ModuleType(n) for n in ("engine", "office_detection")}
        old = {n: sys.modules.get(n) for n in fakes}
        sys.modules.update(fakes)
        try:
            eng = self.make()
            eng.warmup()
            self.assertIs(sys.modules["engine"], fakes["engine"])
            out = eng.detect(["홍길동님 연락처 010-1234-5678"])
            self.assertEqual({s.type for s in out[0]}, {"name", "phone"})
            self.assertIs(sys.modules["engine"], fakes["engine"])
            self.assertIs(sys.modules["office_detection"], fakes["office_detection"])
            for name in ("variants", "office_name_rules", "office_ticket_rules"):
                self.assertNotIn(name, sys.modules)
            # vendor 모듈은 비공개 이름으로만 남는다
            self.assertEqual(eng._iso.modules["engine"].VENDOR_MARK, "office-stub")
            self.assertIn(f"{eng._iso.package}.engine", sys.modules)
        finally:
            for n, m in old.items():
                if m is None:
                    sys.modules.pop(n, None)
                else:
                    sys.modules[n] = m

    # (b) -------------------------------------------------------------- #
    def test_b_aliases_restored_on_exception(self):
        fake = types.ModuleType("engine")
        old = sys.modules.get("engine")
        sys.modules["engine"] = fake
        try:
            eng = self.make()
            with self.assertRaises(RuntimeError):
                eng.detect(["정상 문장", "BOOM 실패"])
            self.assertIs(sys.modules["engine"], fake)
            self.assertNotIn("variants", sys.modules)
            self.assertNotIn("office_detection", sys.modules)
            # 실패 뒤에도 계속 쓸 수 있다
            self.assertEqual(len(eng.detect(["김영희님"])[0]), 1)
        finally:
            if old is None:
                sys.modules.pop("engine", None)
            else:
                sys.modules["engine"] = old

    def test_b_failed_load_leaves_no_modules(self):
        broken = self.model_dir / "broken_vendor"
        shutil.copytree(STUB_VENDOR, broken, ignore=shutil.ignore_patterns("__pycache__"))
        (broken / "variants.py").write_text("raise RuntimeError('import time failure')\n", encoding="utf-8")
        iso = VendorIsolation(broken)
        with self.assertRaises(RuntimeError):
            iso.load()
        self.assertFalse(iso.loaded)
        self.assertFalse([k for k in sys.modules if k.startswith(iso.package)])

        missing = self.model_dir / "missing_vendor"
        missing.mkdir()
        (missing / "engine.py").write_text("X = 1\n", encoding="utf-8")
        eng = ADAPTER.Engine(str(self.model_dir), {"vendor_dir": str(missing)})
        with self.assertRaises(FileNotFoundError):
            eng.warmup()
        with self.assertRaises(RuntimeError):
            with VendorIsolation(missing).active():
                pass

    # (c) -------------------------------------------------------------- #
    def test_c_concurrent_detect_does_not_mix(self):
        eng = self.make()
        eng.warmup()
        names = ["김철수", "이영희", "박민수", "최지우", "정하늘", "강바다", "조은별", "윤서준"]
        texts = {n: [f"{n}님 문의 {i} 연락처 010-{1000 + i}-5678" for i in range(5)] for n in names}
        expected = {n: [[(s.start, s.end, s.type) for s in r] for r in eng.detect(texts[n])] for n in names}
        errors: list[str] = []
        start = threading.Barrier(len(names))

        def work(n: str) -> None:
            start.wait()
            for _ in range(15):
                result = eng.detect(texts[n])
                got = [[(s.start, s.end, s.type) for s in r] for r in result]
                names_seen = {t[s.start:s.end] for t, r in zip(texts[n], result) for s in r if s.type == "name"}
                if got != expected[n] or names_seen != {n}:
                    errors.append(f"{n}: {got} / {names_seen}")
                    return

        threads = [threading.Thread(target=work, args=(n,)) for n in names]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(errors, [])
        self.assertTrue(all(not t.is_alive() for t in threads))

    # (d) -------------------------------------------------------------- #
    def test_d_contract(self):
        eng = self.make()
        texts = ["", "홍길동님 연락처 010-1234-5678", "😀😀𝐀 김철수님 메일 a.b@ex.com", "개인정보 없음"]
        out = eng.detect(texts)
        self.assertEqual(len(out), len(texts))
        self.assertEqual(out[0], [])
        self.assertEqual(out[3], [])
        self.assertEqual(eng.detect([]), [])
        for text, spans in zip(texts, out):
            for s in spans:
                self.assertIs(type(s), Span)
                self.assertFalse(hasattr(s, "source"))
                self.assertTrue(0 <= s.start < s.end <= len(text))
                self.assertTrue(0.0 <= s.score <= 1.0, s)
        by_type = {s.type: s for s in out[2]}
        # 서로게이트 쌍 문자 뒤에서도 좌표는 파이썬 문자 인덱스 그대로다
        self.assertEqual(texts[2][by_type["name"].start:by_type["name"].end], "김철수")
        self.assertEqual(texts[2][by_type["email"].start:by_type["email"].end], "a.b@ex.com")
        self.assertEqual(by_type["name"].score, 1.0)   # 1.7 → 1.0
        self.assertEqual(by_type["email"].score, 0.0)  # -0.25 → 0.0
        self.assertEqual(sanitize(texts, out, PII_TYPES, engine_name="office-bert"), out)
        self.assertEqual([ADAPTER._clamp(x) for x in (float("nan"), "x", 0.4)], [0.0, 0.0, 0.4])

    # (e) -------------------------------------------------------------- #
    def test_e_params_passed_to_office(self):
        params = office_params()
        params["vendor_dir"] = str(STUB_VENDOR)
        eng = ADAPTER.Engine(str(self.model_dir), params)
        self.assertIsNone(eng._iso)  # 생성자는 경로만 저장한다
        self.assertNotIn("torch", sys.modules)
        eng.warmup()
        calls = eng._iso.modules["variants"].CALLS
        self.assertEqual(len(calls), 1)
        call = dict(calls[0])
        self.assertEqual(call.pop("model_dir"), str(self.model_dir / params["model_subdir"]))
        expect = {k: v for k, v in params.items() if k not in ADAPTER.ADAPTER_KEYS}
        self.assertEqual(call, expect)
        eng.warmup()
        self.assertEqual(len(calls), 1)  # 두 번 만들지 않는다

    def test_threads_reapplied_every_detect(self):
        eng = self.make(threads=1)
        eng.warmup()

        class FakeTorch:
            def __init__(self):
                self.n, self.sets = 7, []

            def get_num_threads(self):
                return self.n

            def set_num_threads(self, n):
                self.sets.append(n)
                self.n = n

        fake = FakeTorch()
        eng._office.torch = fake
        eng.detect(["가"])
        fake.n = 9  # 다른 작업 스레드에서 기본값으로 돌아간 상황
        t = threading.Thread(target=eng.detect, args=(["나"],))
        t.start()
        t.join(10)
        self.assertEqual(fake.sets, [1, 1])

    # (f) -------------------------------------------------------------- #
    def test_f_registry_selects_office_bert(self):
        models = self.model_dir / "models"
        target = models / "office-bert"
        target.mkdir(parents=True)
        shutil.copy2(OFFICE_DIR / "engine.json", target / "engine.json")
        shutil.copy2(OFFICE_DIR / "adapter.py", target / "adapter.py")
        shutil.copytree(STUB_VENDOR, target / "vendor", ignore=shutil.ignore_patterns("__pycache__"))
        # A2의 requires 검사를 통과시키기 위한 빈 자리표시 파일(스텁 엔진은 읽지 않는다)
        weights = target / "ner_trained_20261109"
        weights.mkdir()
        for name in ("model_int8_script.pt", "tokenizer.json", "config.json"):
            (weights / name).write_bytes(b"")
        reg = Registry(models)
        reg.scan()
        entry = reg.get(None)
        self.assertEqual(entry.name, "office-bert")
        self.assertTrue(entry.ok, entry.error)
        engine = entry.load()
        self.assertEqual(engine.name, "office-bert")
        out = engine.detect(["홍길동님 010-1234-5678"])
        self.assertEqual(sorted(s.type for s in out[0]), ["name", "phone"])
        self.assertNotIn("torch", sys.modules)

    def test_repo_engine_json_is_valid(self):
        reg = Registry(ROOT / "models")
        reg.scan()
        entry = reg.entries.get("office-bert")
        self.assertIsNotNone(entry)
        self.assertEqual(entry.adapter, "custom")
        self.assertEqual(set(entry.types), set(PII_TYPES))
        self.assertEqual(len(entry.types), 18)
        meta = json.loads((OFFICE_DIR / "engine.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["priority"], 100)
        self.assertEqual(set(entry.params["type_thresholds"]), set(PII_TYPES))
        self.assertEqual(entry.params["threads"], 4)
        self.assertNotIn("torch", sys.modules)


if __name__ == "__main__":
    unittest.main()
