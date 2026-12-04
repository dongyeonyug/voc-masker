"""실행 진입점.

`app/main.py` 는 패키지 안에 있어서 `from . import config` 같은 상대 임포트를 쓴다.
PyInstaller 는 진입 스크립트를 패키지 밖에서 단독 실행하므로 상대 임포트가 깨진다
(ImportError: attempted relative import with no known parent package).

그래서 패키지를 절대 임포트하는 얇은 진입점을 따로 둔다.
개발 중에도 `python run.py` 로 쓸 수 있고, `python -m app.main` 도 그대로 동작한다.

자가 점검(self-test)
    voc-masker.exe --self-test=imports [--out <경로>]
    voc-masker.exe --self-test=engine  [--out <경로>]
 - 서버를 띄우지 않고 결과 JSON 을 --out 에 쓴 뒤 종료 코드로 알린다.
   기본 위치는 로그 폴더의 self-test.json(%LOCALAPPDATA%\\voc-masker\\logs)이다.
 - windowed exe 는 sys.stdout/sys.stderr 가 None 일 수 있다. 화면 출력에 의존하지 않는다.
 - 종료 코드: 0 통과, 1 사용법 오류, 2 import·CPU 빌드 점검 실패, 3 쓸 수 있는 엔진 없음,
   4 엔진 적재·탐지 실패
 - torch 지표는 탐지를 실행한 작업 스레드 안에서 잰다. engine 모드는 지표보다 먼저 엔진을
   적재한다(Office.__init__ 이 torch 를 import 하기 직전에 ONEDNN/OMP 환경변수를 정한다).
 - JSON 에는 경로·원문을 넣지 않는다(오류 사유의 절대 경로는 <path> 로 바꾼다).
"""
from __future__ import annotations

import argparse
import importlib
import importlib.util
import io
import json
import os
import platform
import re
import sys
import tempfile
import threading
import time
from pathlib import Path

# 소스로 실행할 때 backend/ 를 import 경로에 넣는다 (번들에서는 이미 들어 있다)
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

# 오프라인 보장 — 라이브러리가 조용히 네트워크를 조회하지 않게 못 박는다.
# 사내망에서 첫 실행이 수십 초 멈추는 가장 흔한 원인이다.
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")

# --------------------------------------------------------------------------- #
# self-test
# --------------------------------------------------------------------------- #

EXIT_OK, EXIT_USAGE, EXIT_IMPORT, EXIT_NO_ENGINE, EXIT_ENGINE_LOAD = 0, 1, 2, 3, 4
SELF_TEST_MODES = ("imports", "engine")
SELF_TEST_FILE = "self-test.json"

#: 모델 실행에 필요한 라이브러리. 하나라도 import 되지 않으면 종료 코드 2
ML_MODULES = ("torch", "transformers", "tokenizers", "safetensors", "numpy")
#: 앱 자체와 서버 라이브러리. spec 의 hiddenimports 누락을 잡는다
APP_MODULES = ("fastapi", "uvicorn", "sqlalchemy.dialects.sqlite", "openpyxl", "python_multipart", "app.main")
#: transformers 는 지연 import 라서 최상위 import 만으로는 숨은 import 누락이 드러나지 않는다.
#: 모델 로드 경로가 쓰는 이름을 실제로 꺼내 본다
LAZY_ATTRS = {"transformers": ("AutoTokenizer", "AutoConfig", "AutoModelForTokenClassification")}
#: engine 모드가 탐지하는 고정 문장(어댑터의 warmup 문장과 같다). 결과에는 유형과 개수만 쓴다
FIXED_SENTENCE = "홍길동 고객님 연락처는 010-1234-5678 입니다."
#: torch.jit.script 왕복 점검용 모듈. torch 가 소스를 읽어야 하므로 임시 파일로 써서 불러온다
_TINY_SOURCE = (
    "import torch\n"
    "class Tiny(torch.nn.Module):\n"
    "    def forward(self, x):\n"
    "        return x * 2 + 1\n"
)

_PATH_RE = re.compile(r"(?:[A-Za-z]:)?[\\/](?:[^\s'\"<>|:*?\\/]+[\\/])+[^\s'\"<>|:*?\\/]*")


class _UsageError(ValueError):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # argparse 기본은 종료 코드 2 로 끝난다(import 실패와 겹친다)
        raise _UsageError(message)


def _say(text: str) -> None:
    """콘솔이 있을 때만 쓴다. windowed exe 에서는 sys.stdout 이 None 이다."""
    try:
        if sys.stdout is not None:
            print(text, flush=True)
    except (OSError, ValueError):
        pass


def _scrub(text: object) -> str:
    """오류 사유에서 절대 경로(사용자 이름·폴더 구조)를 가리고 길이를 줄인다."""
    value = str(text)
    for prefix in {str(Path.home()), os.environ.get("LOCALAPPDATA") or "", os.environ.get("USERPROFILE") or ""}:
        if prefix:
            value = value.replace(prefix, "<home>")
    value = _PATH_RE.sub("<path>", value)
    return " ".join(value.split())[:240]


def _reason(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {_scrub(exc)}"


def parse_self_test(argv: list[str]) -> tuple[str, str | None] | None:
    """--self-test 인자를 읽는다. 없으면 None. 잘못되면 ValueError."""
    parser = _Parser(add_help=False, allow_abbrev=False)
    parser.add_argument("--self-test", dest="mode", choices=SELF_TEST_MODES)
    parser.add_argument("--out", dest="out")
    ns, _rest = parser.parse_known_args(argv)
    if ns.mode is None:
        return None
    return ns.mode, ns.out


def default_out_path() -> Path:
    try:
        from app import config

        return config.log_dir() / SELF_TEST_FILE
    except Exception:
        return Path(tempfile.gettempdir()) / "voc-masker-self-test.json"


def _write_result(result: dict, out: Path) -> bool:
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(out.name + ".tmp")
        tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, out)
        return True
    except OSError:
        return False


def _import_checks(importer=importlib.import_module) -> tuple[dict, list[str]]:
    """ML 라이브러리와 앱 모듈을 import 한다. (항목별 결과, 실패 이름 목록)."""
    items: dict[str, dict] = {}
    failures: list[str] = []
    for name in (*ML_MODULES, *APP_MODULES):
        started = time.perf_counter()
        try:
            module = importer(name)
            for attr in LAZY_ATTRS.get(name, ()):
                getattr(module, attr)
            items[name] = {
                "ok": True,
                "version": str(getattr(module, "__version__", "") or "") or None,
                "ms": int((time.perf_counter() - started) * 1000),
            }
        except BaseException as exc:  # noqa: BLE001 - DLL 오류(OSError)와 SystemExit 도 기록한다
            if isinstance(exc, KeyboardInterrupt):
                raise
            items[name] = {"ok": False, "error": _reason(exc), "ms": int((time.perf_counter() - started) * 1000)}
            failures.append(f"import:{name}")
    return items, failures


def _torch_script_roundtrip(torch) -> bool:
    """torch.jit.script 로 만든 작은 모듈을 save/load 해서 같은 결과가 나오는지 본다."""
    with tempfile.TemporaryDirectory(prefix="vocst_") as tmp:
        src = Path(tmp) / "vocst_tiny.py"
        src.write_text(_TINY_SOURCE, encoding="utf-8")
        spec = importlib.util.spec_from_file_location("vocst_tiny", src)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        scripted = torch.jit.script(module.Tiny())
        buffer = io.BytesIO()
        torch.jit.save(scripted, buffer)
        buffer.seek(0)
        loaded = torch.jit.load(buffer, map_location="cpu")
        x = torch.tensor([1.0, 2.0, 3.0])
        return bool(torch.equal(loaded(x), x * 2 + 1))


def _torch_metrics(torch) -> tuple[dict, list[str]]:
    """호출한 스레드에서 torch 지표를 잰다. torch 가 없으면 ({}, [])."""
    if torch is None:
        return {}, []
    metrics: dict = {"thread": threading.current_thread().name}
    failures: list[str] = []

    def probe(key, fn):
        try:
            metrics[key] = fn()
        except Exception as exc:  # noqa: BLE001
            metrics[key] = None
            metrics[key + "_error"] = _reason(exc)

    probe("version", lambda: str(torch.__version__))
    probe("cuda", lambda: torch.version.cuda)
    probe("cpu_capability", lambda: str(torch.backends.cpu.get_cpu_capability()))
    probe("qengine", lambda: str(torch.backends.quantized.engine))
    probe("supported_qengines", lambda: [str(e) for e in torch.backends.quantized.supported_engines])
    probe("num_threads", torch.get_num_threads)
    probe("num_interop_threads", torch.get_num_interop_threads)
    probe("jit_script_roundtrip", lambda: _torch_script_roundtrip(torch))

    if metrics.get("cuda") is not None:
        failures.append("torch:cuda_build")  # 사무용 PC 는 CPU 전용 빌드여야 한다
    if metrics.get("jit_script_roundtrip") is not True:
        failures.append("torch:jit_script_roundtrip")
    return metrics, failures


def _enable_qnnpack(torch) -> bool:
    """Mac(arm64) torch 는 기본 qengine 이 none 이라 INT8 TorchScript 를 못 읽는다.

    qengine 이 none 이고 지원 목록에 qnnpack 만 있을 때만 바꾼다(Windows x86 은 fbgemm 이라 해당 없음).
    """
    quantized = torch.backends.quantized
    supported = {str(e) for e in quantized.supported_engines} - {"none"}
    if str(quantized.engine) == "none" and supported == {"qnnpack"}:
        quantized.engine = "qnnpack"
        return True
    return False


def _with_qnnpack_retry(fn, state: dict):
    """qengine 오류일 때만 한 번 qnnpack 으로 바꿔 다시 시도한다. 첫 시도는 항상 그대로 한다."""
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        torch = sys.modules.get("torch")
        if torch is None or "qengine" not in str(exc).lower() or not _enable_qnnpack(torch):
            raise
        state["qengine_workaround"] = "qnnpack"
        return fn()


def _run_imports(result: dict) -> int:
    items, failures = _import_checks()
    result["imports"] = items
    result["failures"] = failures
    if items.get("torch", {}).get("ok"):
        metrics, torch_failures = _torch_metrics(sys.modules.get("torch"))
        result["torch"] = metrics
        failures.extend(torch_failures)
    return EXIT_IMPORT if failures else EXIT_OK


def _run_engine(result: dict) -> int:
    from app import config
    from app.engines.registry import Registry

    registry = Registry(config.models_dir())
    entries = registry.scan()
    entry = registry.get(None)
    engine_info: dict = {
        "candidates": [
            {"name": e.name, "ok": e.ok, "error": _scrub(e.error) if e.error else None}
            for e in entries if e.adapter != "regex_only"
        ],
        "selected": entry.name,
        "adapter": entry.adapter,
    }
    result["engine"] = engine_info
    result["failures"] = []
    if entry.adapter == "regex_only" or not entry.ok:
        result["failures"].append("engine:none")
        return EXIT_NO_ENGINE

    try:
        started = time.perf_counter()
        engine = entry.load()
        engine_info["load_ms"] = int((time.perf_counter() - started) * 1000)
        # warmup 이 Office 를 만든다 → torch import 는 여기서 처음 일어난다
        started = time.perf_counter()
        _with_qnnpack_retry(engine.warmup, engine_info)
        engine_info["warmup_ms"] = int((time.perf_counter() - started) * 1000)
        started = time.perf_counter()
        spans = _with_qnnpack_retry(lambda: engine.detect([FIXED_SENTENCE]), engine_info)[0]
        engine_info["detect_ms"] = int((time.perf_counter() - started) * 1000)
        engine_info["span_count"] = len(spans)
        engine_info["span_types"] = sorted({str(s.type) for s in spans})
        if not spans:
            result["failures"].append("engine:no_spans")
    except Exception as exc:  # noqa: BLE001
        engine_info["error"] = getattr(exc, "code", None) or type(exc).__name__
        engine_info["reason"] = _scrub(getattr(exc, "reason", None) or exc)
        result["failures"].append("engine:load_failed")

    # 지표는 엔진을 만든 뒤, detect 를 실행한 이 스레드에서 잰다
    metrics, torch_failures = _torch_metrics(sys.modules.get("torch"))
    result["torch"] = metrics
    items, _ignored = _import_checks()
    result["imports_after_engine"] = items
    if "engine:load_failed" in result["failures"] or "engine:no_spans" in result["failures"]:
        return EXIT_ENGINE_LOAD
    result["failures"].extend(torch_failures)
    return EXIT_IMPORT if torch_failures else EXIT_OK


def run_self_test(mode: str, out: str | Path | None = None) -> int:
    """점검을 실행하고 결과 JSON 을 쓴 뒤 종료 코드를 돌려준다."""
    # 라이브러리(tqdm, transformers 로깅)가 None 스트림에 쓰다 죽지 않게 한다
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))

    out_path = Path(out) if out else default_out_path()
    result: dict = {
        "schema": 1,
        "mode": mode,
        "python": platform.python_version(),
        "platform": sys.platform,
        "machine": platform.machine(),
        "frozen": bool(getattr(sys, "frozen", False)),
        "cpu_count": os.cpu_count(),
    }
    state: dict = {"code": EXIT_IMPORT if mode == "imports" else EXIT_ENGINE_LOAD}

    def worker() -> None:
        try:
            state["code"] = _run_imports(result) if mode == "imports" else _run_engine(result)
        except BaseException as exc:  # noqa: BLE001
            result.setdefault("failures", []).append("self_test:unexpected")
            result["error"] = _reason(exc)

    started = time.perf_counter()
    thread = threading.Thread(target=worker, name="self-test-worker")
    thread.start()
    thread.join()
    code = int(state["code"])
    result["total_ms"] = int((time.perf_counter() - started) * 1000)
    result["exit_code"] = code
    result["ok"] = code == EXIT_OK
    written = _write_result(result, out_path)
    _say(f"self-test {mode}: {'통과' if code == EXIT_OK else '실패'} (종료 코드 {code})"
         + ("" if written else " — 결과 파일을 쓰지 못했습니다"))
    return code


def main() -> None:
    try:
        parsed = parse_self_test(sys.argv[1:])
    except _UsageError as exc:
        _say(f"사용법: --self-test=imports|engine [--out <경로>] ({exc})")
        raise SystemExit(EXIT_USAGE)
    if parsed is not None:
        raise SystemExit(run_self_test(*parsed))

    from app.main import main as run_server

    run_server()


if __name__ == "__main__":
    main()
