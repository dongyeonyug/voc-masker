"""패키징 파일(spec, bat, ps1, iss, CI, 런북, requirements)의 정적 점검.

Windows 도구(PyInstaller, Inno Setup, PowerShell)는 Mac 에서 돌릴 수 없다. 그래서 문자열·구조
수준에서 필수 항목이 있고 금지 항목이 없는지만 본다. 실제 빌드·설치는 런북(docs/WINDOWS_RUNBOOK.md)으로 한다.

실행:  cd backend && python -m tests.test_packaging_static
"""
from __future__ import annotations

import ast
import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

ROOT = BACKEND.parent
INSTALLER = ROOT / "installer"
BOM = b"\xef\xbb\xbf"
MODEL_SHA256 = "667bb40ec626ed55b1289a6fb6c575bcd59c64f72c752fadbf708402004e7444"


def read(path: Path) -> str:
    return path.read_bytes().decode("utf-8-sig")


def literal_list(tree: ast.AST, name: str) -> list:
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} 목록이 없습니다")


class RequirementsTests(unittest.TestCase):
    def setUp(self):
        self.model = read(BACKEND / "requirements-model.txt")
        self.lines = [l.strip() for l in self.model.splitlines() if l.strip() and not l.strip().startswith("#")]

    def test_model_pins(self):
        self.assertIn("--extra-index-url https://download.pytorch.org/whl/cpu", self.lines)
        for pin in ("torch==2.11.0+cpu", "transformers==4.57.6", "safetensors==0.8.0", "numpy==2.5.4"):
            self.assertIn(pin, self.lines)

    def test_every_requirement_is_pinned_exactly(self):
        for line in self.lines:
            if line.startswith("--"):
                continue
            self.assertRegex(line, r"^[A-Za-z0-9_.\-]+==[^\s;]+(\s*;.*)?$", line)

    def test_transitive_dependencies_are_pinned(self):
        names = {l.split("==")[0].lower() for l in self.lines if "==" in l}
        for dep in ("tokenizers", "huggingface_hub", "regex", "requests", "tqdm", "pyyaml", "filelock", "packaging",
                    "sympy", "networkx", "jinja2", "fsspec", "typing_extensions"):
            self.assertIn(dep, names)

    def test_build_requirements_include_model(self):
        build = read(BACKEND / "requirements-build.txt").splitlines()
        self.assertIn("-r requirements.txt", build)
        self.assertIn("-r requirements-model.txt", build)
        self.assertTrue(any(l.startswith("pyinstaller==") for l in build))


class SpecTests(unittest.TestCase):
    def setUp(self):
        self.text = read(INSTALLER / "voc-masker.spec")
        self.tree = ast.parse(self.text, feature_version=(3, 12))

    def test_excludes_do_not_drop_model_libraries(self):
        excludes = literal_list(self.tree, "excludes")
        for name in ("torch", "transformers", "tokenizers", "safetensors", "numpy"):
            self.assertNotIn(name, excludes)

    def test_explicit_collection(self):
        for needle in ('"torch"', '"tokenizers"', '"safetensors"', "collect_all", 'collect_submodules("transformers.models.auto")',
                       'collect_submodules("transformers.models.bert")', 'collect_data_files("transformers")', "copy_metadata"):
            self.assertIn(needle, self.text)
        for dist in ("transformers", "tokenizers", "huggingface_hub", "safetensors", "numpy", "torch", "regex",
                     "requests", "tqdm", "filelock", "packaging", "pyyaml"):
            self.assertRegex(self.text, rf'"{dist}"')

    def test_adapter_and_vendor_runtime_imports(self):
        hidden = literal_list(self.tree, "hiddenimports")
        for name in ("app.engines.base", "app.engines.isolation", "app.engines.regex_only", "importlib.util", "dataclasses"):
            self.assertIn(name, hidden)

    def test_model_files_are_not_bundled(self):
        # 코드의 문자열(독스트링 제외)에 모델 경로가 없어야 한다
        strings = [n.value for n in ast.walk(self.tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
        strings.remove(ast.get_docstring(self.tree, clean=False))
        for value in strings:
            self.assertNotRegex(value, r"office-bert|ner_trained|model_int8|\.part00")
        self.assertIn("크기는 빌드 스크립트", self.text)
        self.assertNotIn("1GB", self.text)

    def test_windowed_onedir_no_upx_no_placeholders(self):
        self.assertIn("console=False", self.text)
        self.assertIn("upx=False", self.text)
        self.assertNotRegex(self.text, r"TODO|FIXME|XXX")


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.raw = (INSTALLER / "build_windows.bat").read_bytes()
        self.text = self.raw.decode("utf-8")

    def test_crlf_without_bom(self):
        self.assertFalse(self.raw.startswith(BOM))
        self.assertEqual(self.raw.count(b"\n"), self.raw.count(b"\r\n"))

    def test_python_312_and_gates(self):
        self.assertIn("py -3.12 -m venv", self.text)
        self.assertNotRegex(self.text, r"py -m venv")
        self.assertIn("sys.version_info[:2] == (3, 12)", self.text)
        self.assertIn("2.11.0+cpu", self.text)
        self.assertIn("torch.version.cuda is None", self.text)
        self.assertIn("setlocal", self.text)
        self.assertIn("endlocal", self.text)

    def test_size_guard_is_1_8gb_and_marked_provisional(self):
        self.assertIn("1932735283", self.text)  # 1.8 x 1024^3
        self.assertIn("M1 잠정", self.text)
        self.assertIn("DiskSpanning", self.text)

    def test_pipeline_order(self):
        order = ["npm run build", "-m venv", "tests\\test_*.py", "offline_audit.py", "-m PyInstaller",
                 "--self-test=imports", "merge_model.ps1", '"installer\\setup.iss"', "8/8"]
        pos = [self.text.index(s) for s in order]
        self.assertEqual(pos, sorted(pos), dict(zip(order, pos)))

    def test_all_tests_and_m8_both_modes(self):
        self.assertIn("tests\\test_*.py", self.text)
        self.assertIn("VOCMASK_FIXED_FORM=0", self.text)
        self.assertIn("VOCMASK_FIXED_FORM=1", self.text)
        self.assertIn("tests.test_m8", self.text)

    def test_version_injected_and_model_flag(self):
        self.assertIn("/DAppVersion=", self.text)
        self.assertIn("/DWithModel", self.text)

    def test_exit_codes_are_compared_as_strings_not_errorlevel_1(self):
        # "if errorlevel 1" 은 음수 종료 코드(0xC0000135 등)를 통과로 본다
        self.assertNotRegex(self.text, r"(?i)if\s+(not\s+)?errorlevel\s")
        self.assertGreaterEqual(self.text.count('if not "%ERRORLEVEL%"=="0"'), 8)
        for needle in ('set "ST_RC=%ERRORLEVEL%"', 'set "MERGE_RC=%ERRORLEVEL%"', 'set "ISCC_RC=%ERRORLEVEL%"',
                       'set "AUDIT_RC=%ERRORLEVEL%"', 'set "SIZE_RC=%ERRORLEVEL%"'):
            self.assertIn(needle, self.text)

    def test_self_test_wait_has_timeout(self):
        self.assertIn("WaitForExit(600000)", self.text)
        self.assertIn("exit $p.ExitCode", self.text)
        self.assertNotRegex(self.text, r"start \"\" /wait")

    def test_with_model_path_is_verified_and_audited(self):
        self.assertIn("-VerifyOnly", self.text)
        self.assertGreaterEqual(self.text.count("offline_audit.py"), 2)
        self.assertIn('set "VOCMASK_MODELS_DIR=%ROOT%\\models"', self.text)
        # 모델 합친 뒤 감사는 iscc 전에
        self.assertLess(self.text.rindex("offline_audit.py"), self.text.index('"%ISCC%" %ISCC_ARGS%'))

    def test_env_switches_are_space_safe(self):
        self.assertIn('set "WITH_MODEL=1" & installer\\build_windows.bat', self.text)
        self.assertIn('set "SKIP_ISCC=1" & installer\\build_windows.bat', self.text)
        self.assertNotRegex(self.text, r"set WITH_MODEL=1 &|set SKIP_ISCC=1 &")
        self.assertIn('/i "%WITH_MODEL: =%"=="1"', self.text)
        self.assertIn('/i "%SKIP_ISCC: =%"=="1"', self.text)

    def test_wheel_branch_depends_on_torch_wheel_not_folder(self):
        self.assertIn('dir /b "wheels\\win_amd64\\torch-2.11.0+cpu-*.whl"', self.text)
        self.assertNotRegex(self.text, r'if exist "wheels\\win_amd64"')

    def test_missing_self_test_json_is_warned(self):
        self.assertRegex(self.text, r"\[경고\][^\r\n]*self-test-imports\.json")

    def test_every_failure_path_exits_nonzero(self):
        self.assertIn(":fail", self.text)
        self.assertRegex(self.text, r"endlocal & exit /b %RC%")
        self.assertNotRegex(self.text, r"exit /b 0\s*\r?\n\s*:fail")


class ScriptTests(unittest.TestCase):
    def test_powershell_files_have_bom_for_korean(self):
        for name in ("merge_model.ps1", "fetch_wheels.ps1"):
            raw = (INSTALLER / name).read_bytes()
            self.assertTrue(raw.startswith(BOM), f"{name}: Windows PowerShell 5.1 은 BOM 이 없으면 한글이 깨진다")

    def test_model_hash_file(self):
        self.assertEqual((INSTALLER / "model.sha256").read_text(encoding="utf-8").strip(), MODEL_SHA256)

    def test_merge_script(self):
        text = read(INSTALLER / "merge_model.ps1")
        for needle in ("model.part001", "model.part002", "model.sha256", "Get-FileHash", "SHA256",
                       "--self-test=engine", "ner_trained_20261109", "vendor", "Copy-Item", "ReparsePoint", "requires"):
            self.assertIn(needle, text)
        self.assertIn("'app.py', 'office_excel.py'", text)
        # 링크가 아니라 복사
        self.assertNotRegex(text, r"SymbolicLink|mklink|New-Item[^\n]*-ItemType\s+(Junction|HardLink)")
        # 네트워크 접근 없음
        self.assertNotRegex(text, r"Invoke-WebRequest|Invoke-RestMethod|curl|wget|DownloadFile|https?://")
        # 모델 폴더 밖에 쓰지 않는다: 쓰기 대상은 ModelsDest 와 임시 폴더, release 뿐
        self.assertNotRegex(text, r"Remove-Item[^\n]*\$RepoRoot[^\n]*-Recurse")

    def test_merge_script_hardening(self):
        text = read(INSTALLER / "merge_model.ps1")
        # 압축 해제: 한글 항목 이름(UTF-8 플래그 없음)을 다루고 진행 표시를 끈다
        self.assertNotIn("Expand-Archive", text)
        for needle in ("ExtractToDirectory", "GetEncoding(949)", "$ProgressPreference = 'SilentlyContinue'", "System.IO.Compression.FileSystem"):
            self.assertIn(needle, text)
        # stage 에서 검사한 뒤 교체하고, 실패하면 되돌린다
        for needle in ("$StageRoot", "Assert-Requires $meta $subdir $stage", "이전 상태로 되돌렸습니다", "'vendor'", "Move-Item"):
            self.assertIn(needle, text)
        self.assertLess(text.index("Assert-Requires $meta $subdir $stage"), text.index("검사를 통과한 stage"))
        # model_subdir 검증, AppleDouble
        self.assertIn("'^[A-Za-z0-9_.-]+$'", text)
        for bad in ("'.'", "'..'", "'vendor'"):
            self.assertIn(f"-eq {bad}", text)
        self.assertIn("._*", text)
        self.assertIn("__MACOSX", text)
        # 검증 전용 모드와 종료 코드 정규화
        self.assertIn("[switch]$VerifyOnly", text)
        self.assertIn("if ($exitCode -lt 0) { $exitCode = 5 }", text)
        self.assertIn("WaitForExit(600000)", text)

    def test_default_subdir_matches_engine_json(self):
        meta = json.loads((ROOT / "models" / "office-bert" / "engine.json").read_text(encoding="utf-8"))
        self.assertIn(f"'{meta['params']['model_subdir']}'", read(INSTALLER / "merge_model.ps1"))

    def test_engine_json_requires_are_what_merge_produces(self):
        meta = json.loads((ROOT / "models" / "office-bert" / "engine.json").read_text(encoding="utf-8"))
        subdir = meta["params"]["model_subdir"]
        self.assertEqual(
            sorted(meta["requires"]),
            sorted(["adapter.py", "vendor/engine.py", "vendor/variants.py", "vendor/office_detection.py",
                    "vendor/office_name_rules.py", "vendor/office_ticket_rules.py",
                    f"{subdir}/model_int8_script.pt", f"{subdir}/tokenizer.json", f"{subdir}/config.json"]),
        )

    def test_fetch_scripts_download_only_wheels_for_312(self):
        for name in ("fetch_wheels.ps1", "fetch_wheels.sh"):
            text = read(INSTALLER / name)
            for needle in ("pip download", "--platform win_amd64", "--python-version 3.12", "--only-binary=:all:", "requirements-build.txt"):
                self.assertIn(needle, text, name)
        self.assertTrue(os.access(INSTALLER / "fetch_wheels.sh", os.X_OK))
        self.assertNotIn(b"\r", (INSTALLER / "fetch_wheels.sh").read_bytes())


class InnoSetupTests(unittest.TestCase):
    def setUp(self):
        self.raw = (INSTALLER / "setup.iss").read_bytes()
        self.text = self.raw.decode("utf-8-sig").replace("\r\n", "\n")

    def test_utf8_bom_for_korean(self):
        self.assertTrue(self.raw.startswith(BOM))

    def test_privileges_and_version_injection(self):
        self.assertRegex(self.text, r"(?m)^PrivilegesRequired=lowest\s*$")
        self.assertNotIn("PrivilegesRequiredOverridesAllowed", self.text)
        self.assertRegex(self.text, r"(?m)^#ifndef AppVersion")
        self.assertNotRegex(self.text, r'(?m)^#define AppVersion')
        self.assertIn("AppVersion={#AppVersion}", self.text)

    def test_model_is_optional_and_excludes_demo_files(self):
        self.assertRegex(self.text, r"(?s)#ifdef WithModel.*models\\office-bert\\\*.*#endif")
        self.assertIn("{app}\\models\\office-bert", self.text)
        line = next(l for l in self.text.splitlines() if l.startswith("Source:") and "models\\office-bert" in l)
        for pattern in ("app.py", "office_excel.py", "__MACOSX", "._*", "__pycache__"):
            self.assertIn(pattern, line)

    def test_log_and_data_paths_match_config(self):
        self.assertIn(r"{localappdata}\voc-masker\logs", self.text)
        self.assertNotIn(r"{app}\voc-masker.log", self.text)
        from app import config

        with mock.patch.object(config, "is_frozen", return_value=True), \
             mock.patch.dict(os.environ, {"LOCALAPPDATA": "/tmp/LOCAL"}, clear=False):
            os.environ.pop("VOCMASK_DATA_DIR", None)
            os.environ.pop("VOCMASK_LOG_DIR", None)
            data = config.data_dir()
            self.assertEqual(data.name, "voc-masker")
            self.assertEqual(data.parent.name, "LOCAL")
        # Windows 의 로그 위치는 os.name 이 nt 일 때만 계산되므로(Mac 에서는 WindowsPath 를 만들 수 없다) 소스로 확인한다
        source = Path(config.__file__).read_text(encoding="utf-8")
        self.assertIn('Path(local) / "voc-masker" / "logs"', source)
        # 폴더 이름도 config 와 같다(제거 코드가 지우는 이름)
        paths = config.Paths()
        code = self.text[self.text.index("[Code]"):]
        for sub in (paths.work.name, paths.uploads.name, paths.outputs.name):
            self.assertIn(f"RemoveTree(Root + '{sub}')", code)
        self.assertIn("RemoveTree(Root + 'logs')", code)
        self.assertIn(f"'{paths.app_db.name}'", code)
        self.assertIn("{localappdata}\\voc-masker", code)

    def test_two_uninstall_checkboxes_with_defaults(self):
        code = self.text[self.text.index("[Code]"):]
        self.assertEqual(len(re.findall(r"TNewCheckBox\.Create", code)), 2)
        self.assertRegex(code, r"WorkCheck\.Checked := True")
        self.assertRegex(code, r"HistoryCheck\.Checked := False")
        self.assertIn("작업 데이터 삭제", code)
        self.assertIn("처리 이력(app.db) 삭제", code)
        self.assertIn("UninstallSilent", code)  # 조용한 제거는 기본값(작업 데이터 삭제, 이력 보존)
        self.assertIn("DeleteWorkData := True", code)
        self.assertIn("DeleteHistory := False", code)
        # 기본값을 정한 뒤에 조용한 제거가 빠져나간다
        self.assertLess(code.index("DeleteHistory := False"), code.index("if UninstallSilent then\n    Exit;"))

    def test_data_is_deleted_by_code_not_by_install_time_check(self):
        # [UninstallDelete] 의 Check 는 설치할 때 평가돼 제거 로그에 들어갈지 정해진다 -> 체크박스를 반영하지 못한다
        section = self.text[self.text.index("[UninstallDelete]"):self.text.index("[Code]")]
        entries = [l for l in section.splitlines() if l.startswith("Type:")]
        self.assertTrue(entries)
        for l in entries:
            self.assertNotIn("Check:", l)
            self.assertNotRegex(l, r"app\.db|\\work|\\uploads|\\outputs|\\logs|voc-masker\\")
        code = self.text[self.text.index("[Code]"):]
        self.assertIn("CurUninstallStep <> usPostUninstall", code)
        self.assertEqual(code.count("DelTree(Path, True, True, True)"), 1)
        for name in ("app.db'", "app.db-wal'", "app.db-shm'", "app.db.bak-*'"):
            self.assertIn(name, code)
        self.assertIn("FindFirst(", code)
        self.assertIn("RemoveDir(DataRoot)", code)
        # 삭제 경로는 데이터 폴더 아래로 한정한다
        self.assertIn("IsUnderDataRoot(Path)", code)
        self.assertEqual(code.count("if not IsUnderDataRoot(Path) then"), 2)
        self.assertIn("Pos('..', Full) = 0", code)
        # 체크박스 값만으로 삭제를 결정한다
        self.assertRegex(code, r"if DeleteWorkData then\s+begin\s+RemoveTree")
        self.assertRegex(code, r"if DeleteHistory then\s+RemoveHistoryFiles")

    def test_uninstall_refuses_while_app_runs(self):
        code = self.text[self.text.index("[Code]"):]
        self.assertIn("tasklist", code)
        self.assertIn("voc-masker.exe", code)
        self.assertLess(code.index("if AppIsRunning then"), code.index("CreateCustomForm"))

    def test_create_custom_form_has_both_signatures(self):
        code = self.text[self.text.index("[Code]"):]
        self.assertIn("#if Ver >= 0x06060000", code)
        self.assertIn("CreateCustomForm(ScaleX(440), ScaleY(190), False, False)", code)
        self.assertIn("Form := CreateCustomForm();", code)

    def test_provisional_size_note_and_diskspanning(self):
        self.assertIn("1.8GiB", self.text)
        self.assertIn("M1 잠정", self.text)
        self.assertIn(";DiskSpanning=yes", self.text)

    def test_no_admin_only_locations(self):
        self.assertNotIn("PrivilegesRequired=admin", self.text)
        self.assertNotRegex(self.text, r"\{pf\}|\{commonappdata\}|HKLM")


class CiWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.path = ROOT / ".github" / "workflows" / "windows-build.yml"
        self.text = read(self.path)

    def test_yaml_parses_if_available(self):
        try:
            import yaml
        except ImportError:
            # PyYAML 이 없으면 구조를 문자열로만 본다(탭 없음, 최상위 키)
            self.assertNotIn("\t", self.text)
            for key in ("name:", "on:", "permissions:", "jobs:"):
                self.assertRegex(self.text, rf"(?m)^{key}")
            return
        data = yaml.safe_load(self.text)
        self.assertIn("bundle", data["jobs"])
        steps = data["jobs"]["bundle"]["steps"]
        self.assertTrue(steps)

    def test_trigger_is_manual_only(self):
        try:
            import yaml
        except ImportError:
            yaml = None
        if yaml is not None:
            data = yaml.safe_load(self.text)
            triggers = data.get(True, data.get("on"))
            self.assertEqual(list(triggers), ["workflow_dispatch"])
        self.assertRegex(self.text, r"(?m)^on:\s*\n  workflow_dispatch:\s*\n\s*\npermissions:")
        self.assertNotRegex(self.text, r"(?m)^\s*(push|pull_request|pull_request_target|schedule|workflow_run):")

    def test_guard_handles_korean_names_and_unreadable_paths(self):
        self.assertIn("[Console]::OutputEncoding = [Text.UTF8Encoding]::new()", self.text)
        self.assertIn("git -c core.quotePath=false ls-files", self.text)
        self.assertIn("unreadable path", self.text)
        self.assertNotRegex(self.text, r"Test-Path -LiteralPath \$f -PathType Leaf\)\) \{ continue \}")

    def test_native_command_failures_are_checked(self):
        self.assertGreaterEqual(self.text.count("$LASTEXITCODE"), 9)
        for needle in ("npm ci failed", "npm run build failed", "pip install failed", "pip upgrade failed"):
            self.assertIn(needle, self.text)

    def test_supply_chain_notes_and_credentials(self):
        self.assertIn("persist-credentials: false", self.text)
        self.assertIn("SHA 고정", self.text)

    def test_self_test_step_has_timeouts(self):
        step = self.text[self.text.index("- name: Self-test imports (required)"):self.text.index("- name: Guard - no model in the bundle")]
        self.assertIn("timeout-minutes: 15", step)
        self.assertIn("WaitForExit(600000)", step)
        self.assertNotIn("-Wait", step)

    def test_python_312_and_retention(self):
        self.assertIn("python-version: '3.12'", self.text)
        self.assertRegex(self.text, r"retention-days: 1\b")
        self.assertIn("actions/upload-artifact@v4", self.text)
        self.assertIn("private", self.text.lower())
        self.assertRegex(self.text, r"(?m)^permissions:\s*\n\s+contents: read")

    def test_step_order(self):
        order = ["Guard - no model, large file", "Frontend build", "Python dependencies", "Backend tests",
                 "Offline audit", "PyInstaller bundle", "Self-test imports (required)", "Guard - no model in the bundle",
                 "Zip the bundle", "actions/upload-artifact@v4"]
        pos = [self.text.index(s) for s in order]
        self.assertEqual(pos, sorted(pos), dict(zip(order, pos)))
        self.assertIn("--self-test=imports", self.text)
        self.assertIn("tests.test_m8", self.text)
        self.assertIn("VOCMASK_FIXED_FORM", self.text)

    def test_self_test_failure_fails_the_job(self):
        self.assertRegex(self.text, r"if \(\$p\.ExitCode -ne 0\) \{ throw")
        self.assertNotIn("continue-on-error", self.text)

    def test_does_not_reference_models_or_wheels(self):
        for forbidden in ("VOCMASK_MODELS_DIR", "VOCMASK_OFFICE_VENDOR", "model.part", "merge_model", "fetch_wheels",
                          "--find-links", "--no-index", "WithModel", "office-bert", "models/", "models\\", "wheels"):
            self.assertNotIn(forbidden, self.text, forbidden)
        self.assertNotRegex(self.text, r"path:[^\n]*(model|wheel)")

    def test_does_not_run_anything_outside_the_runner(self):
        self.assertNotRegex(self.text, r"git (init|push|remote)")
        self.assertNotIn("secrets.", self.text)


class GitignoreTests(unittest.TestCase):
    def test_torch_wheel_ignored_after_allow_rule(self):
        lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        allow = lines.index("!backend/wheels/**/*.whl")
        torch = lines.index("backend/wheels/**/torch-*.whl")
        self.assertGreater(torch, allow)
        self.assertIn("release/", lines)
        self.assertIn("*.part[0-9]*", lines)
        self.assertIn("model.zip", lines)
        self.assertIn("!models/office-bert/engine.json", lines)
        self.assertIn("!models/office-bert/adapter.py", lines)
        self.assertNotIn("!models/office-bert/vendor", lines)


class GitattributesTests(unittest.TestCase):
    def test_line_endings_pinned(self):
        lines = (ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines()
        for rule in ("*.bat text eol=crlf", "*.ps1 text eol=crlf", "*.iss text eol=crlf", "*.sh text eol=lf"):
            self.assertIn(rule, lines)

    def test_files_match_the_rules_now(self):
        for name in ("build_windows.bat", "merge_model.ps1", "fetch_wheels.ps1", "setup.iss"):
            raw = (INSTALLER / name).read_bytes()
            self.assertEqual(raw.count(b"\n"), raw.count(b"\r\n"), name)
        self.assertNotIn(b"\r", (INSTALLER / "fetch_wheels.sh").read_bytes())


class RunbookTests(unittest.TestCase):
    def setUp(self):
        self.text = read(ROOT / "docs" / "WINDOWS_RUNBOOK.md")
        parts = re.split(r"(?m)^## ", self.text)
        self.sections = {}
        for part in parts[1:]:
            m = re.match(r"(\d+)\. ", part)
            if m:
                self.sections[int(m.group(1))] = part

    def test_eleven_sections_each_with_expected_and_remedy(self):
        self.assertEqual(sorted(self.sections), list(range(1, 12)))
        for n, body in self.sections.items():
            self.assertIn("기대 결과", body, f"{n}번에 기대 결과가 없다")
            self.assertIn("실패 시 조치", body, f"{n}번에 실패 시 조치가 없다")

    def test_required_facts(self):
        for needle in ("fbgemm", "Windows에서 확인 필요", "55초", "1,800MB", "M3", "한글 사용자명", "%LOCALAPPDATA%\\voc-masker\\logs",
                       "1.8GB", "DiskSpanning", "app.db.bak-v", "purge_state", "10분",
                       "--self-test=engine", "--self-test=imports", "/api/health", "SmartScreen", "Working Set",
                       "못 잡을 수 있다", "Windows 수치가 아니다", "이어하기", "재출력", "E_PURGE_PARTIAL",
                       "3-2. 제거 검증", "/VERYSILENT", "--require-hashes", "node_modules", "1,932,735,283", "x86` 또는 `fbgemm`",
                       "-SimpleMatch -Encoding UTF8", "Split-Path $HOME -Leaf", "DiskSliceSize"):
            self.assertIn(needle, self.text, needle)

    def test_unrun_commands_are_flagged(self):
        self.assertIn("한 번도 실행하지 않았다", self.text)


class PythonCompatTests(unittest.TestCase):
    def test_new_files_parse_as_python_312(self):
        for path in (BACKEND / "run.py", INSTALLER / "voc-masker.spec", Path(__file__),
                     BACKEND / "tests" / "test_selftest.py"):
            ast.parse(read(path), filename=str(path), feature_version=(3, 12))

    def test_no_debug_leftovers(self):
        for path in (BACKEND / "run.py", INSTALLER / "voc-masker.spec", INSTALLER / "build_windows.bat",
                     INSTALLER / "merge_model.ps1", INSTALLER / "setup.iss", ROOT / "docs" / "WINDOWS_RUNBOOK.md"):
            text = read(path)
            self.assertNotRegex(text, r"\bTODO\b|\bFIXME\b|\bHACK\b|\bdebugger\b", str(path))
        self.assertNotRegex(read(BACKEND / "run.py"), r"breakpoint\(|pdb")


if __name__ == "__main__":
    unittest.main()
