"""A5: 오프라인 감사가 모델 폴더 소스(models/**/*.py)와 VOCMASK_MODELS_DIR 엔진을 다루는지.

스텁 vendor(tests/fixtures/office_stub_vendor)로 만든 모델 폴더를 쓴다. torch·가중치 불필요.

실행: cd backend && .venv/bin/python -m tests.test_offline_audit_models
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
OFFICE_DIR = ROOT / "models" / "office-bert"
STUB_VENDOR = Path(__file__).resolve().parent / "fixtures" / "office_stub_vendor"
AUDIT = ROOT / "installer" / "offline_audit.py"

#: 모델 코드에서 잡아야 하는 네트워크 import 형태
BAD_SOURCES = {
    "plain_requests.py": "import requests\n",
    "from_urllib.py": "from urllib import request\n",
    "urllib_request.py": "import urllib.request as ur\n",
    "comma_socket.py": "import os, socket\n",
    "indented_http.py": "def f():\n    from http.client import HTTPSConnection\n",
    "dynamic.py": "mod = __import__('socket')\n",
    "importlib_dyn.py": "import importlib\nm = importlib.import_module(\"httpx\")\n",
}


def load_audit():
    """매번 새 모듈로 불러온다(FINDINGS 가 모듈 전역이라 테스트끼리 섞이지 않게)."""
    spec = importlib.util.spec_from_file_location("offline_audit_under_test", AUDIT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_stub_models(root: Path) -> Path:
    """models/office-bert 와 같은 모양의 폴더. vendor 는 스텁, 가중치는 빈 자리표시 파일."""
    models = root / "models"
    target = models / "office-bert"
    target.mkdir(parents=True)
    shutil.copy2(OFFICE_DIR / "engine.json", target / "engine.json")
    shutil.copy2(OFFICE_DIR / "adapter.py", target / "adapter.py")
    shutil.copytree(STUB_VENDOR, target / "vendor", ignore=shutil.ignore_patterns("__pycache__"))
    weights = target / "ner_trained_20261109"
    weights.mkdir()
    for name in ("model_int8_script.pt", "tokenizer.json", "config.json"):
        (weights / name).write_bytes(b"")
    return models


def scan(module) -> list[tuple[str, str, str]]:
    module.FINDINGS.clear()
    with contextlib.redirect_stdout(io.StringIO()):
        module.scan_static()
    return list(module.FINDINGS)


class StaticModelScanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="voc-audit-", ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.models = make_stub_models(self.root)

    def tearDown(self):
        self.temp.cleanup()

    def test_models_glob_registered(self):
        self.assertIn("models/**/*.py", load_audit().SOURCE_GLOBS)

    def test_clean_stub_has_no_failure(self):
        audit = load_audit()
        with mock.patch.dict(os.environ, {"VOCMASK_MODELS_DIR": str(self.models)}):
            targets = [rel for is_model, _, rel in audit._targets() if is_model]
            findings = scan(audit)
        self.assertIn("$VOCMASK_MODELS_DIR/office-bert/adapter.py", targets)
        self.assertIn("$VOCMASK_MODELS_DIR/office-bert/vendor/variants.py", targets)
        model_fails = [f for f in findings if f[0] == "fail" and "VOCMASK_MODELS_DIR" in f[1]]
        self.assertEqual(model_fails, [])

    def test_network_imports_in_model_folder_fail(self):
        vendor = self.models / "office-bert" / "vendor"
        for name, body in BAD_SOURCES.items():
            (vendor / name).write_text(body, encoding="utf-8")
        audit = load_audit()
        with mock.patch.dict(os.environ, {"VOCMASK_MODELS_DIR": str(self.models)}):
            findings = scan(audit)
        failed = {f[1].split(":")[0].rsplit("/", 1)[-1] for f in findings if f[0] == "fail"}
        for name in BAD_SOURCES:
            self.assertIn(name, failed, f"{name} 의 네트워크 import 를 놓쳤다")
        # 같은 형태라도 app 코드의 socket 은 기존처럼 참고(note)로 남는다
        self.assertIn(("note", "backend/app/main.py:11", "import socket"),
                      [f for f in findings if f[1].startswith("backend/app/main.py")])

    def test_models_glob_under_root_is_scanned(self):
        """저장소 models/ 아래 소스는 VOCMASK_MODELS_DIR 없이도 SOURCE_GLOBS 로 검사된다."""
        (self.models / "office-bert" / "vendor" / "leak.py").write_text(
            "import requests\n", encoding="utf-8")
        audit = load_audit()
        audit.ROOT = self.root  # 가짜 저장소 루트: models/ 만 있다
        env = {k: v for k, v in os.environ.items() if k != "VOCMASK_MODELS_DIR"}
        with mock.patch.dict(os.environ, env, clear=True):
            findings = scan(audit)
        self.assertIn(("fail", "models/office-bert/vendor/leak.py:1", "모델 코드의 네트워크 모듈 import requests"),
                      findings)

    def test_main_exit_code(self):
        audit = load_audit()
        with mock.patch.dict(os.environ, {"VOCMASK_MODELS_DIR": str(self.models)}), \
                mock.patch.object(sys, "argv", ["offline_audit.py"]), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(audit.main(), 0)
        (self.models / "office-bert" / "vendor" / "leak.py").write_text("import socket\n", encoding="utf-8")
        audit = load_audit()
        with mock.patch.dict(os.environ, {"VOCMASK_MODELS_DIR": str(self.models)}), \
                mock.patch.object(sys, "argv", ["offline_audit.py"]), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(audit.main(), 1)


class OfflineRunTests(unittest.TestCase):
    """--run 경로: VOCMASK_MODELS_DIR 의 엔진(스텁 office-bert)으로 전 구간을 돈다."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="voc-audit-run-", ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def run_audit(self, models: Path) -> tuple[int, str]:
        audit = load_audit()
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"VOCMASK_MODELS_DIR": str(models),
                                          "VOCMASK_LOG_DIR": str(self.root / "logs")}), \
                contextlib.redirect_stdout(out):
            code = audit.run_without_network()
        return code, out.getvalue()

    def test_run_uses_models_dir_engine(self):
        code, out = self.run_audit(make_stub_models(self.root))
        self.assertEqual(code, 0, out)
        self.assertIn("office-bert (등록 2개)", out)
        self.assertIn("전 구간 통과", out)

    def test_run_fails_when_models_dir_engine_unusable(self):
        models = make_stub_models(self.root)
        (models / "office-bert" / "ner_trained_20261109" / "config.json").unlink()
        code, out = self.run_audit(models)
        self.assertEqual(code, 1, out)
        self.assertIn("더미 엔진으로 돌았습니다", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
