"""엔진 인터페이스 — 시스템과 마스킹 모델의 유일한 접점.

규격 문서: docs/ENGINE_SPEC.md
이 파일을 바꾸면 팀원이 만든 어댑터가 깨진다. 변경 시 규격 문서와 버전을 함께 올린다.
"""
from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Sequence

log = logging.getLogger(__name__)

SPEC_VERSION = "1.0"

#: 가려야 할 개인정보 18종. 순서는 의미 없음.
PII_TYPES: tuple[str, ...] = (
    "name", "phone", "email", "address",
    "rrn", "card_no", "account_no",
    "ticket_no", "seat_no",
    "birth", "member_no", "user_id", "password",
    "passport_no", "foreign_reg_no", "driver_lic_no",
    "car_no", "disability_no",
)

#: 사람이 검수 화면·열 설정에서 고를 수 있는 유형. 엔진이 내는 18종 + 위 18종에 없는 정보를 위한 '기타'.
#: 엔진 규격(PII_TYPES)은 그대로 두고, 사용자가 직접 가릴 때만 쓴다.
OTHER_TYPE = "other"
USER_TYPES: tuple[str, ...] = PII_TYPES + (OTHER_TYPE,)

#: 화면·마스킹 토큰에 쓰는 한글 이름.
PII_LABELS: dict[str, str] = {
    "name": "이름",
    "phone": "전화번호",
    "email": "이메일",
    "address": "주소",
    "rrn": "주민등록번호",
    "card_no": "카드번호",
    "account_no": "계좌번호",
    "ticket_no": "승차권번호",
    "seat_no": "좌석번호",
    "birth": "생년월일",
    "member_no": "회원번호",
    "user_id": "아이디",
    "password": "비밀번호",
    "passport_no": "여권번호",
    "foreign_reg_no": "외국인등록번호",
    "driver_lic_no": "운전면허번호",
    "car_no": "차량번호",
    "disability_no": "장애인등록증번호",
    OTHER_TYPE: "기타",
}

#: 검수 화면 하이라이트 색 그룹. 18색을 쓰면 읽을 수 없어 3개로 묶는다.
SEVERITY: dict[str, str] = {
    # 유출되면 치명적 — 고유식별정보와 금융정보
    "rrn": "high", "passport_no": "high", "foreign_reg_no": "high",
    "driver_lic_no": "high", "disability_no": "high",
    "card_no": "high", "account_no": "high",
    # 연락처 계열
    "name": "mid", "phone": "mid", "email": "mid",
    "address": "mid", "birth": "mid",
    # 그 외
    "ticket_no": "low", "seat_no": "low", "member_no": "low",
    "user_id": "low", "password": "low", "car_no": "low",
    OTHER_TYPE: "low",
}


@dataclass(frozen=True, slots=True)
class Span:
    """원문에서 가려야 할 한 구간. 좌표는 문자 인덱스."""

    start: int
    end: int
    type: str
    score: float = 1.0

    def __post_init__(self) -> None:
        if self.start < 0 or self.end <= self.start:
            raise ValueError(f"잘못된 좌표: start={self.start} end={self.end}")

    @property
    def length(self) -> int:
        return self.end - self.start

    def overlaps(self, other: "Span") -> bool:
        return self.start < other.end and other.start < self.end


class MaskingEngine(ABC):
    """마스킹 엔진. 문자열 목록을 받아 Span 목록을 돌려준다."""

    #: 화면·처리 기록에 표시되는 이름. 엔진마다 유일해야 한다.
    name: str = "unnamed"
    version: str = "0.0.0"
    #: 이 엔진이 탐지할 수 있는 유형. 여기 없는 유형의 Span은 시스템이 버린다.
    types: tuple[str, ...] = ()
    #: 유형별 확신도 검수 기준(review_below_table). None 이면 모든 유형에 0.60(기존 동작).
    #: 레지스트리가 engine.json 으로 채운다. describe() 로 작업 DB meta 에 남아 재시작 후에도 같다.
    review_below: dict[str, float] | None = None

    def warmup(self) -> None:
        """모델을 메모리에 올린다. 시스템 시작 시 한 번 호출된다."""
        return None

    @abstractmethod
    def detect(self, texts: Sequence[str]) -> list[list[Span]]:
        """texts와 같은 길이의 리스트를 돌려준다."""
        raise NotImplementedError

    # ------------------------------------------------------------------ #

    def describe(self) -> dict:
        info = {
            "name": self.name,
            "version": self.version,
            "types": list(self.types),
            "spec": SPEC_VERSION,
        }
        if self.review_below is not None:
            info["review_below"] = dict(self.review_below)
        return info


#: 유형별 검수 기준 계산에 쓰는 여유. 기준 = min(thr + margin, (thr + 1) / 2)
REVIEW_MARGIN = 0.10


def review_below_table(params: dict | None) -> dict[str, float] | None:
    """engine.json params 로 유형별 확신도 검수 기준표를 만든다.

    - `review_below` 키가 없으면 None — 모든 유형에 기존 0.60 을 쓴다(U10 기본값).
    - `review_below` 가 객체면 적힌 유형은 그 값을, 적히지 않은 유형은
      `type_thresholds` 의 thr 로 min(thr + 0.10, (thr + 1) / 2) 를 쓴다.
      `"auto"` 는 빈 객체와 같다(전부 계산값).
    - 표에 없는 유형은 verify 가 0.60 을 쓴다. 잘못된 값(숫자 아님, 0~1 밖)은 버린다.
    """
    params = params or {}
    raw = params.get("review_below")
    if raw is None:
        return None
    if raw == "auto":
        raw = {}
    if not isinstance(raw, dict):
        log.warning("engine.json review_below 형식이 잘못돼 무시합니다(객체 또는 \"auto\")")
        return None
    table: dict[str, float] = {}
    thresholds = params.get("type_thresholds")
    for typ, thr in (thresholds.items() if isinstance(thresholds, dict) else ()):
        value = _unit(thr)
        if value is not None:
            table[str(typ)] = round(min(value + REVIEW_MARGIN, (value + 1) / 2), 4)
    for typ, limit in raw.items():
        value = _unit(limit)
        if value is not None:
            table[str(typ)] = round(value, 4)
    return table


def _unit(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if 0.0 <= value <= 1.0 else None


def sanitize(
    texts: Sequence[str],
    results: list[list[Span]],
    allowed: tuple[str, ...],
    *,
    engine_name: str = "?",
) -> list[list[Span]]:
    """엔진 출력을 신뢰하지 않고 검사·정리한다.

    팀원이 만든 어댑터가 규격을 어겨도 시스템이 죽지 않게 하는 방어선.
    - 길이 불일치는 예외 (작업을 진행하면 행이 어긋난다)
    - 좌표 범위 초과, 미선언 유형은 버리고 경고
    - 겹치는 Span은 긴 것을 남긴다
    """
    if len(results) != len(texts):
        raise ValueError(
            f"엔진 '{engine_name}' 출력 길이 불일치: "
            f"입력 {len(texts)}개, 출력 {len(results)}개"
        )

    allowed_set = set(allowed)
    cleaned: list[list[Span]] = []
    dropped = 0

    for text, spans in zip(texts, results):
        if not spans:
            cleaned.append([])
            continue
        n = len(text)
        ok: list[Span] = []
        for s in spans:
            if s.type not in allowed_set:
                dropped += 1
                continue
            if s.start < 0 or s.end > n or s.end <= s.start:
                dropped += 1
                continue
            ok.append(s)
        cleaned.append(resolve_overlaps(ok))

    if dropped:
        log.warning("엔진 '%s' Span %d개를 버렸습니다 (좌표 또는 유형 오류)", engine_name, dropped)
    return cleaned


def resolve_overlaps(spans: list[Span]) -> list[Span]:
    """겹치는 Span을 정리한다. 긴 것 우선, 같으면 확신도 높은 것 우선."""
    if len(spans) <= 1:
        return list(spans)
    ordered = sorted(spans, key=lambda s: (-s.length, -s.score, s.start))
    kept: list[Span] = []
    for s in ordered:
        if any(s.overlaps(k) for k in kept):
            continue
        kept.append(s)
    return sorted(kept, key=lambda s: s.start)
