"""정규식 더미 엔진.

용도 두 가지.
1. 개발·테스트 — 모델 없이 입력부터 산출까지 전 구간을 돌린다.
2. 폴백 — models/ 에 등록된 엔진이 없을 때 시스템이 죽지 않게 한다.

실제 성능은 낮다 (평가셋 재현율 약 28%). 이름을 잡을 수 없기 때문이다.
이 엔진의 숫자를 성능 근거로 쓰면 안 된다.
"""
from __future__ import annotations

import re
from typing import Sequence

from .base import MaskingEngine, Span, resolve_overlaps

# 개인정보가 아닌 것 — 아래에 걸리면 Span을 내지 않는다.
NON_PII = re.compile(
    r"(?:1544-7788|1588-7788)"                 # 기관 대표번호
    r"|(?:KTX|무궁화|새마을|ITX|누리로)\s?\d{1,4}"  # 열차번호
)

PATTERNS: dict[str, re.Pattern[str]] = {
    "phone": re.compile(r"(?<!\d)01[016789][\s.\-]?\d{3,4}[\s.\-]?\d{4}(?!\d)"),
    "rrn": re.compile(r"(?<!\d)\d{6}\s*-\s*[1-8]\d{6}(?!\d)"),
    "foreign_reg_no": re.compile(r"(?<!\d)\d{6}\s*-\s*[5-8]\d{6}(?!\d)"),
    "card_no": re.compile(r"(?<!\d)\d{4}(?:[\s\-]\d{4}){3}(?!\d)"),
    # 은행명은 단서일 뿐 개인정보가 아니므로 번호 부분만 그룹으로 잡는다
    "account_no": re.compile(
        r"(?:국민|신한|우리|농협|하나|기업|카카오뱅크|케이뱅크|토스|새마을금고|신협|수협|우체국|부산)"
        r"(?:은행)?\s*(\d{2,6}(?:-\d{2,6}){2,3})"
    ),
    "ticket_no": re.compile(r"(?<!\d)\d{5}-\d{4}-\d{5}-\d{2}(?!\d)"),
    "seat_no": re.compile(r"\d{1,2}\s?호차\s?\d{1,2}\s?[A-Da-d]\s?석"),
    "email": re.compile(
        r"(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+"
        r"(?:\.[A-Za-z0-9\-]+)+(?![A-Za-z0-9_\-])"
    ),
    "passport_no": re.compile(r"(?<![A-Za-z0-9])[MSRODmsrod]\d{8}(?![A-Za-z0-9])"),
    "driver_lic_no": re.compile(r"(?<!\d)\d{2}-\d{2}-\d{6}-\d{2}(?!\d)"),
    "car_no": re.compile(r"(?<!\d)\d{2,3}[가-힣]\d{4}(?!\d)"),
    "disability_no": re.compile(r"(?<!\d)\d{4}-\d{4}-\d{4}-\d{4}(?!\d)"),
}

# 문맥 단어와 값 사이에 올 수 있는 것 — 조사와 기호만.
# \D{0,6} 처럼 쓰면 욕심껏 글자를 먹어서 값의 앞부분을 잘라먹는다
# (실제로 "비밀번호는 Korail@1234" 에서 "Kora" 까지 먹고 "il@1234" 만 잡혔다).
GAP = r"[\s은는이가:=·,\-]{0,6}"

# 문맥 단어가 앞에 있을 때만 인정하는 유형 (오탐이 많아서)
CONTEXT_REQUIRED: dict[str, re.Pattern[str]] = {
    # A-2213 처럼 접두 문자와 하이픈이 붙는 형태까지 받는다
    "member_no": re.compile(
        r"(?:회원번호|멤버십\s?번호|회원\s?번호)" + GAP + r"([A-Za-z]?-?\d[\dA-Za-z\-]{3,14})"
    ),
    "user_id": re.compile(
        r"(?:아이디|ID|id)" + GAP + r"([A-Za-z][A-Za-z0-9._\-]{3,19})"
    ),
    "password": re.compile(
        r"(?:비밀번호|패스워드|비번)" + GAP + r"(\S{4,20}?)(?=[\s,.)]|$)"
    ),
    "birth": re.compile(r"(\d{4}\s?년\s?\d{1,2}\s?월\s?\d{1,2}\s?일)"),
}


class Engine(MaskingEngine):
    name = "regex-dummy"
    version = "1.0.0"
    types = (
        "phone", "email", "rrn", "card_no", "account_no",
        "ticket_no", "seat_no", "passport_no", "foreign_reg_no",
        "driver_lic_no", "car_no", "disability_no",
        "member_no", "user_id", "password", "birth",
    )

    def detect(self, texts: Sequence[str]) -> list[list[Span]]:
        return [self._one(t or "") for t in texts]

    # ------------------------------------------------------------------ #

    def _one(self, text: str) -> list[Span]:
        if not text:
            return []

        # 개인정보가 아닌 구간을 먼저 모아 제외 대상으로 쓴다
        blocked = [(m.start(), m.end()) for m in NON_PII.finditer(text)]

        found: list[Span] = []
        for typ, pat in PATTERNS.items():
            for m in pat.finditer(text):
                # 그룹이 있으면 그룹 1만 가린다 (은행명 등 단서는 남긴다)
                s, e = m.span(1) if pat.groups else m.span()
                if _inside(s, e, blocked):
                    continue
                found.append(Span(s, e, typ, 0.80))

        for typ, pat in CONTEXT_REQUIRED.items():
            for m in pat.finditer(text):
                s, e = m.span(1)
                if _inside(s, e, blocked):
                    continue
                found.append(Span(s, e, typ, 0.60))

        return resolve_overlaps(found)


def _inside(start: int, end: int, blocked: list[tuple[int, int]]) -> bool:
    return any(start < b_end and b_start < end for b_start, b_end in blocked)
