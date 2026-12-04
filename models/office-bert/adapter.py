"""사무용 마스킹 모델(office-bert) 어댑터.

모델 팀 코드(vendor/ 의 engine.py, variants.py, office_*.py)는 수정하지 않고
`app.engines.isolation.VendorIsolation` 으로 비공개 이름 아래에 불러온다.
 - 생성자는 경로만 저장한다(torch 를 import 하지 않는다)
 - warmup 에서 격리 구간 안에 `variants.Office(**params)` 를 만든다
 - detect 는 입력 길이를 맞추고, score 를 [0,1] 로 자르고, vendor 의 `source` 는 버린다
 - detect 마다 torch 스레드 수를 다시 적용한다(작업 스레드에서 기본값으로 돌아갈 수 있다)
"""
from __future__ import annotations

import math
import os
import sys
import threading
from pathlib import Path
from typing import Sequence

from app.engines.base import MaskingEngine, Span
from app.engines.isolation import VendorIsolation

#: engine.json params 중 Office 생성자로 넘기지 않는 어댑터 전용 키.
ADAPTER_KEYS = ("model_subdir", "vendor_dir")
WARMUP_TEXT = "홍길동 고객님 연락처는 010-1234-5678 입니다."


class Engine(MaskingEngine):
    def __init__(self, model_dir: str, params: dict):
        params = dict(params or {})
        self.model_dir = Path(model_dir)
        self.vendor_dir = self.model_dir / str(params.get("vendor_dir") or "vendor")
        self.weights_dir = self.model_dir / str(params.get("model_subdir") or "")
        self.office_params = {k: v for k, v in params.items() if k not in ADAPTER_KEYS}
        self.threads = max(1, min(int(self.office_params.get("threads", 4)), os.cpu_count() or 1))
        self._iso: VendorIsolation | None = None
        self._office = None
        self._build_lock = threading.Lock()

    # ------------------------------------------------------------------ #

    def _ensure_loaded(self):
        if self._office is not None:
            return self._office
        with self._build_lock:
            if self._office is None:
                iso = VendorIsolation(self.vendor_dir)
                iso.load()
                with iso.active() as mods:
                    office = mods["variants"].Office(model_dir=str(self.weights_dir), **self.office_params)
                self._iso = iso
                self._office = office
        return self._office

    def warmup(self) -> None:
        self._ensure_loaded()
        self.detect([WARMUP_TEXT])

    def _apply_threads(self) -> None:
        torch = getattr(self._office, "torch", None) or sys.modules.get("torch")
        if torch is None:
            return
        try:
            if torch.get_num_threads() != self.threads:
                torch.set_num_threads(self.threads)
        except (AttributeError, RuntimeError):
            pass

    def detect(self, texts: Sequence[str]) -> list[list[Span]]:
        office = self._ensure_loaded()
        assert self._iso is not None
        out: list[list[Span]] = []
        with self._iso.active():
            self._apply_threads()
            for text in texts:
                if not isinstance(text, str) or not text:
                    out.append([])
                    continue
                out.append(_convert(text, office.detect(text)))
        return out


def _clamp(score) -> float:
    try:
        x = float(score)
    except (TypeError, ValueError):
        return 0.0
    if math.isnan(x):
        return 0.0
    return min(1.0, max(0.0, x))


def _convert(text: str, spans) -> list[Span]:
    n = len(text)
    result: list[Span] = []
    for s in spans or ():
        start, end = int(s.start), int(s.end)
        if start < 0 or end > n or end <= start:
            continue
        result.append(Span(start, end, str(s.type), _clamp(getattr(s, "score", 1.0))))
    return result
