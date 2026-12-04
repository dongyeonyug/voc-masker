"""로깅 설정 — 파일 로그는 허용된 이벤트와 오류 코드만 남긴다(deny-by-default).

파일 로그(U4)
 - 위치: config.log_dir() / voc-masker.log, 5MB × 3 로테이션, 시작할 때 7일 지난 *.log* 삭제
 - 허용 목록(ALLOWED_EVENTS)에 있는 이벤트 키만 기록한다. 메시지 본문(msg/args)은 쓰지 않는다
 - 필드 값은 숫자·불리언·짧은 토큰([A-Za-z0-9_.:-])만 쓰고 나머지는 <redacted>
 - 이벤트가 아닌 WARNING 이상 기록은 logger 이름과 수준만 남긴다(log_warning / log_error)
 - traceback 은 쓰지 않는다. 예외가 붙은 기록은 code=<오류 코드> 로 축약한다
콘솔(stderr)
 - sys.stderr 가 None(windowed exe)이면 붙이지 않는다(F17)
 - SanitizingFormatter 로 data/uploads/work/outputs 아래 절대경로를 <uploads>/… 로 바꾼다
서드파티 로거(uvicorn, transformers, torch …)는 WARNING 이상만 받는다.
"""
from __future__ import annotations

import logging
import logging.handlers
import re
import sys
import time
from pathlib import Path

LOG_NAME = "voc-masker.log"
MAX_BYTES = 5 * 1024 * 1024
BACKUP_COUNT = 3
KEEP_DAYS = 7

#: §9 Observability 구조화 이벤트 + 일반 경고·오류 표식
ALLOWED_EVENTS = frozenset({
    "app_started",
    "engine_loaded", "engine_load_failed", "batch_done", "job_finished",
    "retention_sweep", "purge_failed", "migration_applied", "migration_failed", "self_test",
    "log_warning", "log_error",
})

THIRD_PARTY = (
    "uvicorn", "uvicorn.access", "uvicorn.error", "fastapi", "starlette", "multipart",
    "python_multipart", "transformers", "torch", "tokenizers", "huggingface_hub", "filelock",
    "urllib3", "httpx", "httpcore", "asyncio", "sqlalchemy", "openpyxl", "PIL", "numpy",
    "onnxruntime",
)

_SAFE_TOKEN = re.compile(r"^[A-Za-z0-9_.:\-]{1,64}$")
_MARK = "_voc_masker_handler"


def event(logger: logging.Logger, name: str, level: int = logging.INFO, **fields) -> None:
    """구조화 이벤트를 남긴다. 파일 로그에는 name 과 안전한 필드만 들어간다."""
    text = " ".join(f"{k}={v}" for k, v in fields.items())
    logger.log(level, "%s %s", name, text, extra={"event": name, "event_fields": fields})


def _safe_value(value) -> str:
    if value is None or isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        return repr(value) if isinstance(value, float) else str(value)
    text = str(value)
    return text if _SAFE_TOKEN.match(text) else "<redacted>"


def _safe_logger(name: str) -> str:
    top = (name or "root").split(".")[0]
    return top if _SAFE_TOKEN.match(top) else "<redacted>"


class EventFilter(logging.Filter):
    """허용 이벤트와 WARNING 이상만 통과시킨다."""

    def filter(self, record: logging.LogRecord) -> bool:
        name = getattr(record, "event", None)
        if name is not None:
            return name in ALLOWED_EVENTS
        return record.levelno >= logging.WARNING


class EventFormatter(logging.Formatter):
    """msg/args/traceback 을 쓰지 않는 파일 로그 형식."""

    def __init__(self) -> None:
        super().__init__(datefmt="%Y-%m-%dT%H:%M:%S")

    def format(self, record: logging.LogRecord) -> str:
        name = getattr(record, "event", None)
        parts = [self.formatTime(record, self.datefmt), record.levelname]
        if name is not None and name in ALLOWED_EVENTS:
            parts.append(f"event={name}")
            fields = getattr(record, "event_fields", None) or {}
            for key, value in fields.items():
                if _SAFE_TOKEN.match(str(key)):
                    parts.append(f"{key}={_safe_value(value)}")
        else:
            kind = "log_error" if record.levelno >= logging.ERROR else "log_warning"
            parts.append(f"event={kind}")
            parts.append(f"logger={_safe_logger(record.name)}")
        code = getattr(record, "code", None)
        if code is not None:
            parts.append(f"code={_safe_value(code)}")
        elif record.exc_info:
            parts.append("code=E_UNKNOWN")
        return " ".join(parts)

    def formatException(self, ei) -> str:  # traceback 은 파일 로그에 쓰지 않는다
        return ""

    def formatStack(self, stack_info) -> str:
        return ""


class QuietRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """기록 실패(폴더 삭제·잠금 등)를 조용히 버린다.

    기본 handleError 는 traceback 과 기록 내용을 stderr 에 출력한다(원문이 섞일 수 있다).
    """

    def handleError(self, record: logging.LogRecord) -> None:
        return


def sanitize_text(text: str, roots: list[tuple[str, Path]]) -> str:
    """roots 아래 절대경로를 <token>/… 로 바꾼다. 경로 뒤 같은 줄의 꼬리까지 가린다."""
    variants: list[tuple[str, str]] = []
    for token, root in roots:
        for form in {str(root), root.as_posix(), str(root).replace("/", "\\")}:
            if form:
                variants.append((form, token))
    # 긴 경로부터 바꿔야 data 가 uploads 를 먼저 먹지 않는다
    for form, token in sorted(variants, key=lambda v: len(v[0]), reverse=True):
        pattern = re.escape(form) + r"(?:[\\/][^'\"\n]*)?"
        text = re.sub(pattern, f"<{token}>/…", text)
    return text


class SanitizingFormatter(logging.Formatter):
    """메시지와 예외 문자열의 데이터 폴더 경로를 토큰으로 바꾼다."""

    def __init__(self, roots: list[tuple[str, Path]], fmt: str | None = None) -> None:
        super().__init__(fmt or "%(asctime)s %(levelname)-7s %(name)s — %(message)s")
        self.roots = roots

    def format(self, record: logging.LogRecord) -> str:
        return sanitize_text(super().format(record), self.roots)

    def formatException(self, ei) -> str:
        return sanitize_text(super().formatException(ei), self.roots)


def roots_for(paths) -> list[tuple[str, Path]]:
    out: list[tuple[str, Path]] = []
    for token in ("uploads", "work", "outputs", "data"):
        p = getattr(paths, token, None)
        if p is None:
            continue
        p = Path(p)
        out.append((token, p))
        try:
            resolved = p.resolve()
            if resolved != p:
                out.append((token, resolved))
        except OSError:
            pass
    return out


def prune_old_logs(log_dir: Path, days: int = KEEP_DAYS, now: float | None = None) -> int:
    """mtime 이 days 일을 넘은 *.log* 를 지운다. 지운 개수."""
    now = time.time() if now is None else now
    removed = 0
    if not log_dir.is_dir():
        return 0
    for p in log_dir.glob("*.log*"):
        try:
            if p.is_file() and now - p.stat().st_mtime > days * 86400:
                p.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def configure(paths, log_dir: Path | None) -> Path | None:
    """여러 번 불러도 핸들러가 쌓이지 않는다. 파일 로그 경로(못 만들면 None)를 돌려준다."""
    root = logging.getLogger()
    for h in list(root.handlers):
        if getattr(h, _MARK, False):
            root.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass
    root.setLevel(logging.INFO)
    for name in THIRD_PARTY:
        logging.getLogger(name).setLevel(logging.WARNING)

    roots = roots_for(paths)
    if sys.stderr is not None:
        stream = logging.StreamHandler(sys.stderr)
        stream.setFormatter(SanitizingFormatter(roots))
        setattr(stream, _MARK, True)
        root.addHandler(stream)

    if log_dir is None:
        return None
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        prune_old_logs(log_dir)
        target = log_dir / LOG_NAME
        fh = QuietRotatingFileHandler(
            target, maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT, encoding="utf-8", delay=True,
        )
    except OSError:
        return None
    fh.addFilter(EventFilter())
    fh.setFormatter(EventFormatter())
    setattr(fh, _MARK, True)
    root.addHandler(fh)
    return target
