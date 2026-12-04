"""models/ 폴더를 훑어 엔진을 등록한다.

규칙
 - models/<폴더>/engine.json 이 있으면 엔진 후보로 본다
 - adapter 값에 따라 내장 어댑터를 쓰거나, 같은 폴더의 adapter.py 를 불러온다
 - engine.json 이 잘못됐으면 건너뛰고 이유를 기록한다. 시스템은 계속 동작한다
 - 등록된 엔진이 하나도 없으면 regex-dummy 가 폴백으로 남는다
"""
from __future__ import annotations

import importlib.util
import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .base import PII_TYPES, MaskingEngine, review_below_table
from . import regex_only

log = logging.getLogger(__name__)

BUILTIN_ADAPTERS = ("regex_only", "bert_token_cls", "custom")
E_ENGINE_LOAD = "E_ENGINE_LOAD"


class EngineLoadError(RuntimeError):
    """엔진 적재 실패. str() 은 오류 코드라서 작업 오류(job.error)에 코드만 남는다."""

    def __init__(self, reason: str, code: str = E_ENGINE_LOAD) -> None:
        super().__init__(code)
        self.code = code
        self.reason = reason


@dataclass
class EngineEntry:
    name: str
    version: str
    adapter: str
    types: tuple[str, ...]
    path: Path | None
    params: dict = field(default_factory=dict)
    notes: str = ""
    error: str | None = None
    priority: int = 0
    requires: tuple[str, ...] = ()
    load_error: str | None = None  # "코드: 짧은 사유" (경로 마스킹). reload() 전까지 유지
    load_ms: int | None = None
    _instance: MaskingEngine | None = field(default=None, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def loaded(self) -> bool:
        return self._instance is not None

    def load(self) -> MaskingEngine:
        # 이중 확인 잠금: 동시에 처음 불러도 _build 는 한 번만 돈다(메모리 2배 방지)
        if self._instance is not None:
            return self._instance
        with self._lock:
            if self._instance is not None:
                return self._instance
            if not self.ok:
                raise EngineLoadError(f"등록 오류: {self.error}")
            if self.load_error is not None:  # 실패를 캐시한다. reload() 전까지 다시 시도하지 않는다
                raise EngineLoadError(self.load_error)
            started = time.perf_counter()
            try:
                instance = _build(self)
            except Exception as exc:
                self.load_error = f"{E_ENGINE_LOAD}: {_short_reason(exc, self.path)}"
                log.warning("엔진 적재 실패: %s — %s", self.name, self.load_error)
                raise EngineLoadError(self.load_error) from exc
            self.load_ms = int((time.perf_counter() - started) * 1000)
            self._instance = instance
            return instance

    def reload(self) -> None:
        """캐시한 인스턴스와 적재 실패를 버린다. 다음 load() 가 다시 시도한다."""
        with self._lock:
            self._instance = None
            self.load_error = None
            self.load_ms = None

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "version": self.version,
            "adapter": self.adapter,
            "types": list(self.types),
            "notes": self.notes,
            "ok": self.ok,
            "error": self.error,
            "priority": self.priority,
            "loaded": self.loaded,
            "load_ms": self.load_ms,
            "load_error": self.load_error,
            "path": str(self.path) if self.path else None,
        }


class Registry:
    def __init__(self, models_dir: Path) -> None:
        self.models_dir = models_dir
        self.entries: dict[str, EngineEntry] = {}

    def scan(self) -> list[EngineEntry]:
        self.entries.clear()

        fallback = EngineEntry(
            name=regex_only.Engine.name,
            version=regex_only.Engine.version,
            adapter="regex_only",
            types=regex_only.Engine.types,
            path=None,
            notes="내장 더미 엔진. 개발·폴백용이며 성능 근거로 쓸 수 없습니다.",
        )
        self.entries[fallback.name] = fallback

        if not self.models_dir.is_dir():
            log.info("models 폴더가 없습니다: %s", self.models_dir)
            return self.list()

        for child in sorted(self.models_dir.iterdir()):
            if not child.is_dir() or child.name.startswith((".", "_")):
                continue
            entry = _read_meta(child)
            if entry.name in self.entries and entry.name != fallback.name:
                entry.error = f"이름이 중복됩니다: {entry.name}"
            self.entries[entry.name] = entry
            if entry.ok:
                log.info("엔진 등록: %s (%s)", entry.name, entry.adapter)
            else:
                log.warning("엔진 건너뜀: %s — %s", child.name, entry.error)

        return self.list()

    def list(self) -> list[EngineEntry]:
        return list(self.entries.values())

    def get(self, name: str | None) -> EngineEntry:
        if name and name in self.entries:
            return self.entries[name]
        # ok 인 비더미 엔트리 중 (-priority, name) 최상위. load_error 와 무관하게 고른다:
        # 런타임 적재 실패 뒤 더미로 조용히 넘어가지 않게 한다.
        candidates = [e for e in self.entries.values() if e.ok and e.adapter != "regex_only"]
        if candidates:
            return min(candidates, key=lambda e: (-e.priority, e.name))
        return self.entries[regex_only.Engine.name]


# ---------------------------------------------------------------------- #


def _read_meta(folder: Path) -> EngineEntry:
    meta_path = folder / "engine.json"
    base = EngineEntry(
        name=folder.name, version="?", adapter="?", types=(), path=folder
    )

    if not meta_path.is_file():
        base.error = "engine.json이 없습니다"
        return base

    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception as exc:
        base.error = f"engine.json을 읽을 수 없습니다: {exc}"
        return base

    name = str(meta.get("name") or folder.name).strip()
    adapter = str(meta.get("adapter") or "").strip()
    types = tuple(str(t) for t in meta.get("types") or ())
    requires = meta.get("requires") or ()

    entry = EngineEntry(
        name=name,
        version=str(meta.get("version") or "?"),
        adapter=adapter,
        types=types,
        path=folder,
        params=dict(meta.get("params") or {}),
        notes=str(meta.get("notes") or ""),
    )

    try:
        entry.priority = int(meta.get("priority") or 0)
    except (TypeError, ValueError):
        entry.error = f"priority 값이 잘못됐습니다: {meta.get('priority')!r}"
        return entry
    if not isinstance(requires, (list, tuple)) or not all(isinstance(r, str) for r in requires):
        entry.error = "requires는 파일 경로 목록이어야 합니다"
        return entry
    entry.requires = tuple(requires)

    if adapter not in BUILTIN_ADAPTERS:
        entry.error = f"adapter 값이 잘못됐습니다: '{adapter}' (가능: {', '.join(BUILTIN_ADAPTERS)})"
        return entry
    if not types:
        entry.error = "types가 비어 있습니다"
        return entry

    unknown = [t for t in types if t not in PII_TYPES]
    if unknown:
        entry.error = f"알 수 없는 유형 코드: {', '.join(unknown)}"
        return entry
    if adapter == "custom" and not (folder / "adapter.py").is_file():
        entry.error = "adapter가 custom인데 adapter.py가 없습니다"
        return entry

    root = folder.resolve()
    for rel in entry.requires:
        target = (folder / rel).resolve()
        if Path(rel).is_absolute() or not target.is_relative_to(root):
            entry.error = f"requires 경로가 모델 폴더 밖을 가리킵니다: {rel}"
            return entry
        if not target.is_file():
            entry.error = f"필수 파일 없음: {rel}"
            return entry

    return entry


_ABS_PATH = re.compile(r"(?<![\w<>.])(?:[A-Za-z]:)?[\\/](?:[^\s'\"<>|\\/]+[\\/])+")


def _short_reason(exc: BaseException, folder: Path | None) -> str:
    """오류 사유를 짧게 줄이고 절대 경로를 가린다(사용자 이름·폴더 구조 노출 방지)."""
    text = f"{type(exc).__name__}: {exc}"
    if folder is not None:
        for p in {str(folder.resolve()), str(folder)}:
            text = text.replace(p, "<model>")
    text = _ABS_PATH.sub("…/", text)
    text = " ".join(text.split())
    return text[:200]


def _build(entry: EngineEntry) -> MaskingEngine:
    if entry.adapter == "regex_only":
        return regex_only.Engine()

    if entry.adapter == "custom":
        engine = _load_custom(entry)
    elif entry.adapter == "bert_token_cls":
        engine = _load_bert(entry)
    else:  # 여기 오면 _read_meta 검사가 새고 있는 것
        raise RuntimeError(f"처리할 수 없는 adapter: {entry.adapter}")

    engine.name = entry.name
    engine.version = entry.version
    engine.types = entry.types
    engine.review_below = review_below_table(entry.params)
    return engine


def _load_custom(entry: EngineEntry) -> MaskingEngine:
    path = entry.path / "adapter.py"  # type: ignore[operator]
    spec = importlib.util.spec_from_file_location(f"engine_{entry.name}", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"adapter.py를 불러올 수 없습니다: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    cls = getattr(module, "Engine", None)
    if cls is None:
        raise RuntimeError("adapter.py에 Engine 클래스가 없습니다")
    # review_below 는 시스템이 쓰는 키다. 어댑터(모델 생성자)로 넘기지 않는다
    return cls(str(entry.path), {k: v for k, v in entry.params.items() if k != "review_below"})


def _load_bert(entry: EngineEntry) -> MaskingEngine:
    # M4에서 구현한다. 지금은 명확한 메시지로 거절한다.
    raise RuntimeError(
        "bert_token_cls 어댑터는 아직 구현되지 않았습니다 (M4 예정). "
        "지금은 adapter를 custom으로 하고 adapter.py를 넣어 주세요."
    )
