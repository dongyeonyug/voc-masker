"""run.py --self-test 검사 (순수 파이썬 로직. torch 없이 돈다).

 - 인자 해석, 오류 사유의 경로 가림, 종료 코드 0/2/3/4, 결과 JSON 기록
 - windowed exe 처럼 sys.stdout/sys.stderr 가 None 이어도 죽지 않는다
 - torch 지표는 엔진을 만든 뒤, detect 를 실행한 같은 작업 스레드에서 잰다
 - qengine 이 none 이고 qnnpack 만 있을 때만 qnnpack 으로 바꾼다(Mac 전용 우회)

실행:  cd backend && python -m tests.test_selftest
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

import run  # noqa: E402

ADAPTER_SRC = '''
import sys
import threading
from app.engines.base import MaskingEngine, Span

_ev = sys.modules["_vocst_events"]


class Engine(MaskingEngine):
    def __init__(self, model_dir, params):
        _ev.events.append(("init", threading.get_ident()))

    def warmup(self):
        _ev.events.append(("warmup", threading.get_ident()))
        if _ev.warmup_errors:
            raise _ev.warmup_errors.pop(0)

    def detect(self, texts):
        _ev.events.append(("detect", threading.get_ident()))
        return [[Span(0, 3, "name")] if _ev.spans else [] for _ in texts]
'''


def make_models(root: Path, requires: list[str] | None = None) -> Path:
    folder = root / "models" / "stub"
    folder.mkdir(parents=True)
    meta = {"name": "stub-engine", "version": "1", "adapter": "custom", "priority": 10, "types": ["name"]}
    if requires is not None:
        meta["requires"] = requires
    (folder / "engine.json").write_text(json.dumps(meta), encoding="utf-8")
    (folder / "adapter.py").write_text(ADAPTER_SRC, encoding="utf-8")
    return root / "models"


class SelfTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="selftest_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.out = self.tmp / "out" / "self-test.json"
        self.events = types.ModuleType("_vocst_events")
        self.events.events = []
        self.events.warmup_errors = []
        self.events.spans = True
        sys.modules["_vocst_events"] = self.events
        self.addCleanup(sys.modules.pop, "_vocst_events", None)
        self._env = dict(os.environ)
        self.addCleanup(self._restore_env)

    def _restore_env(self) -> None:
        os.environ.clear()
        os.environ.update(self._env)

    def result(self) -> dict:
        return json.loads(self.out.read_text(encoding="utf-8"))

    def use_models(self, path: Path) -> None:
        os.environ["VOCMASK_MODELS_DIR"] = str(path)


class ParseTests(unittest.TestCase):
    def test_no_self_test(self):
        self.assertIsNone(run.parse_self_test([]))
        self.assertIsNone(run.parse_self_test(["--port", "8900", "--no-browser"]))

    def test_modes_and_out(self):
        self.assertEqual(run.parse_self_test(["--self-test=imports"]), ("imports", None))
        self.assertEqual(run.parse_self_test(["--self-test=engine", "--out", "a b.json"]), ("engine", "a b.json"))
        self.assertEqual(run.parse_self_test(["--self-test", "engine", "--out=x.json"]), ("engine", "x.json"))

    def test_bad_mode_is_usage_error_not_exit_2(self):
        with self.assertRaises(ValueError):
            run.parse_self_test(["--self-test=bogus"])
        with self.assertRaises(ValueError):
            run.parse_self_test(["--self-test"])


class ScrubTests(unittest.TestCase):
    def test_paths_and_user_names_removed(self):
        text = (r"DLL load failed: C:\Users\홍길동\AppData\Local\Programs\VOC Masker\_internal\torch\lib\c10.dll "
                "그리고 /Users/홍길동/work/a.xlsx 실패")
        out = run._scrub(text)
        self.assertNotIn("홍길동", out)
        self.assertNotIn("AppData", out)
        self.assertIn("<path>", out)

    def test_long_text_is_cut(self):
        self.assertLessEqual(len(run._scrub("x " * 500)), 240)

    def test_home_dir_removed(self):
        self.assertNotIn(str(Path.home()), run._scrub(f"error at {Path.home()}"))


class ImportsModeTests(SelfTestBase):
    def fake_importer(self, fail: set[str], seen: dict):
        def importer(name: str):
            if name in fail:
                raise ModuleNotFoundError(f"No module named '{name}' in C:\\Users\\홍길동\\x\\y")
            mod = types.ModuleType(name)
            mod.__version__ = "1.0"
            for attr in run.LAZY_ATTRS.get(name, ()):
                setattr(mod, attr, object())
            if name == "torch":
                mod.version = types.SimpleNamespace(cuda=None)
                mod.__version__ = "2.11.0+cpu"
                mod.backends = types.SimpleNamespace(
                    cpu=types.SimpleNamespace(get_cpu_capability=lambda: "AVX2"),
                    quantized=types.SimpleNamespace(engine="fbgemm", supported_engines=["fbgemm", "x86"]),
                )

                def threads():
                    seen["thread"] = threading.current_thread()
                    return 4

                mod.get_num_threads = threads
                mod.get_num_interop_threads = lambda: 1
                sys.modules["torch"] = mod
            return mod

        return importer

    def run_imports(self, fail=(), roundtrip=True):
        seen: dict = {}
        original_importer = run._import_checks
        original_script = run._torch_script_roundtrip
        saved_torch = sys.modules.pop("torch", None)

        def patched(importer=None):
            return original_importer(self.fake_importer(set(fail), seen))

        run._import_checks = patched
        run._torch_script_roundtrip = lambda torch: roundtrip

        def restore():
            run._import_checks = original_importer
            run._torch_script_roundtrip = original_script
            sys.modules.pop("torch", None)
            if saved_torch is not None:
                sys.modules["torch"] = saved_torch

        self.addCleanup(restore)
        code = run.run_self_test("imports", self.out)
        return code, seen

    def test_pass_writes_json_and_measures_in_worker_thread(self):
        code, seen = self.run_imports()
        self.assertEqual(code, 0)
        data = self.result()
        self.assertTrue(data["ok"])
        self.assertEqual(data["exit_code"], 0)
        self.assertEqual(data["torch"]["num_threads"], 4)
        self.assertEqual(data["torch"]["cpu_capability"], "AVX2")
        self.assertEqual(data["torch"]["qengine"], "fbgemm")
        self.assertIsNone(data["torch"]["cuda"])
        self.assertEqual(data["torch"]["thread"], "self-test-worker")
        self.assertIsNot(seen["thread"], threading.main_thread())

    def test_import_failure_is_exit_2_and_json_has_no_path(self):
        code, _ = self.run_imports(fail={"transformers"})
        self.assertEqual(code, 2)
        raw = self.out.read_bytes()
        data = json.loads(raw.decode("utf-8"))
        self.assertIn("import:transformers", data["failures"])
        self.assertNotIn("홍길동".encode("utf-8"), raw)

    def test_lazy_transformers_names_are_checked(self):
        saved = sys.modules.pop("torch", None)

        def restore():
            sys.modules.pop("torch", None)
            if saved is not None:
                sys.modules["torch"] = saved

        self.addCleanup(restore)
        seen = {}
        importer = self.fake_importer(set(), seen)

        def broken(name):
            mod = importer(name)
            if name == "transformers":
                del mod.AutoTokenizer
            return mod

        items, failures = run._import_checks(broken)
        self.assertFalse(items["transformers"]["ok"])
        self.assertIn("import:transformers", failures)

    def test_torch_missing_is_exit_2(self):
        code, _ = self.run_imports(fail={"torch"})
        self.assertEqual(code, 2)
        self.assertNotIn("torch", self.result())

    def test_cuda_build_or_script_failure_is_exit_2(self):
        code, _ = self.run_imports(roundtrip=False)
        self.assertEqual(code, 2)
        self.assertIn("torch:jit_script_roundtrip", self.result()["failures"])

    def test_none_streams_do_not_crash(self):
        out, err = sys.stdout, sys.stderr
        sys.stdout = sys.stderr = None
        try:
            code, _ = self.run_imports()
        finally:
            for stream in (sys.stdout, sys.stderr):
                if stream is not None:
                    stream.close()
            sys.stdout, sys.stderr = out, err
        self.assertEqual(code, 0)
        self.assertTrue(self.out.is_file())

    def test_default_out_uses_log_dir(self):
        os.environ["VOCMASK_LOG_DIR"] = str(self.tmp / "logs")
        self.assertEqual(run.default_out_path(), (self.tmp / "logs" / "self-test.json").resolve())


class EngineModeTests(SelfTestBase):
    def test_no_models_dir_is_exit_3(self):
        self.use_models(self.tmp / "nothing")
        self.assertEqual(run.run_self_test("engine", self.out), 3)
        data = self.result()
        self.assertEqual(data["engine"]["selected"], "regex-dummy")
        self.assertIn("engine:none", data["failures"])

    def test_registered_with_missing_required_file_is_exit_3(self):
        self.use_models(make_models(self.tmp, requires=["ner/model_int8_script.pt"]))
        self.assertEqual(run.run_self_test("engine", self.out), 3)
        cand = self.result()["engine"]["candidates"]
        self.assertEqual(len(cand), 1)
        self.assertFalse(cand[0]["ok"])
        self.assertIn("model_int8_script.pt", cand[0]["error"])

    def test_pass_builds_engine_before_metrics_in_same_thread(self):
        self.use_models(make_models(self.tmp))
        order: list[tuple[str, int]] = []
        original = run._torch_metrics

        def spy(torch):
            order.append(("metrics", threading.get_ident()))
            return original(torch)

        run._torch_metrics = spy
        self.addCleanup(setattr, run, "_torch_metrics", original)
        self.assertEqual(run.run_self_test("engine", self.out), 0)
        names = [e[0] for e in self.events.events + order]
        self.assertEqual(names, ["init", "warmup", "detect", "metrics"])
        detect_thread = dict(self.events.events)["detect"]
        self.assertEqual(order[0][1], detect_thread)
        self.assertNotEqual(detect_thread, threading.get_ident())
        data = self.result()
        self.assertEqual(data["engine"]["selected"], "stub-engine")
        self.assertEqual(data["engine"]["span_types"], ["name"])
        self.assertNotIn("qengine_workaround", data["engine"])

    def test_load_failure_is_exit_4_without_path(self):
        self.use_models(make_models(self.tmp))
        self.events.warmup_errors = [RuntimeError(r"fail C:\Users\홍길동\AppData\x\y.pt")]
        self.assertEqual(run.run_self_test("engine", self.out), 4)
        raw = self.out.read_bytes()
        self.assertNotIn("홍길동".encode("utf-8"), raw)
        self.assertNotIn(b"Traceback", raw)
        self.assertEqual(self.result()["engine"]["error"], "RuntimeError")

    def test_no_spans_is_exit_4(self):
        self.use_models(make_models(self.tmp))
        self.events.spans = False
        self.assertEqual(run.run_self_test("engine", self.out), 4)
        self.assertIn("engine:no_spans", self.result()["failures"])

    def fake_torch(self, engine: str, supported: list[str]):
        torch = types.ModuleType("torch")
        torch.__version__ = "9.9"
        torch.version = types.SimpleNamespace(cuda=None)
        torch.backends = types.SimpleNamespace(
            cpu=types.SimpleNamespace(get_cpu_capability=lambda: "DEFAULT"),
            quantized=types.SimpleNamespace(engine=engine, supported_engines=supported),
        )
        torch.get_num_threads = lambda: 4
        torch.get_num_interop_threads = lambda: 1
        saved = sys.modules.get("torch")
        sys.modules["torch"] = torch
        original = run._torch_script_roundtrip
        run._torch_script_roundtrip = lambda t: True

        def restore():
            run._torch_script_roundtrip = original
            if saved is None:
                sys.modules.pop("torch", None)
            else:
                sys.modules["torch"] = saved

        self.addCleanup(restore)
        return torch

    def test_qnnpack_workaround_only_for_none_plus_qnnpack(self):
        self.use_models(make_models(self.tmp))
        torch = self.fake_torch("none", ["qnnpack"])
        self.events.warmup_errors = [RuntimeError("Unknown qengine")]
        self.assertEqual(run.run_self_test("engine", self.out), 0)
        self.assertEqual(torch.backends.quantized.engine, "qnnpack")
        self.assertEqual(self.result()["engine"]["qengine_workaround"], "qnnpack")
        self.assertEqual([e[0] for e in self.events.events].count("warmup"), 2)

    def test_no_workaround_on_x86_engines(self):
        self.use_models(make_models(self.tmp))
        torch = self.fake_torch("fbgemm", ["fbgemm", "x86"])
        self.events.warmup_errors = [RuntimeError("Unknown qengine")]
        self.assertEqual(run.run_self_test("engine", self.out), 4)
        self.assertEqual(torch.backends.quantized.engine, "fbgemm")
        self.assertNotIn("qengine_workaround", self.result()["engine"])

    def test_no_workaround_when_other_engines_exist(self):
        self.use_models(make_models(self.tmp))
        torch = self.fake_torch("none", ["qnnpack", "fbgemm"])
        self.events.warmup_errors = [RuntimeError("Unknown qengine")]
        self.assertEqual(run.run_self_test("engine", self.out), 4)
        self.assertEqual(torch.backends.quantized.engine, "none")


class SubprocessTests(SelfTestBase):
    def run_cli(self, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
        e = dict(os.environ)
        e.update(env or {})
        return subprocess.run([sys.executable, str(BACKEND / "run.py"), *args],
                              capture_output=True, text=True, timeout=120, env=e, cwd=self.tmp)

    def test_cli_exit_codes(self):
        empty = self.tmp / "empty-models"
        empty.mkdir()
        proc = self.run_cli("--self-test=engine", f"--out={self.out}", env={"VOCMASK_MODELS_DIR": str(empty)})
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        self.assertEqual(self.result()["exit_code"], 3)
        proc = self.run_cli("--self-test=bogus")
        self.assertEqual(proc.returncode, 1)

    def test_cli_imports_matches_environment(self):
        # torch 가 있는 환경이면 0, 없으면 2. 어느 쪽이든 JSON 이 남고 종료 코드와 같다
        proc = self.run_cli("--self-test=imports", "--out", str(self.out))
        self.assertIn(proc.returncode, (0, 2), proc.stdout + proc.stderr)
        self.assertEqual(self.result()["exit_code"], proc.returncode)
        has_torch = importlib_has("torch")
        self.assertEqual(proc.returncode == 0, has_torch and importlib_has("transformers"))


def importlib_has(name: str) -> bool:
    import importlib.util

    return importlib.util.find_spec(name) is not None


if __name__ == "__main__":
    unittest.main()
