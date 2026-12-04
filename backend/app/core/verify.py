"""처리 후 재검사 — 조용한 실패를 막는 안전망.

엔진과 무관하게 돌아가는 정규식 검사다. 마스킹이 끝난 텍스트에
전화번호·주민번호 같은 형태가 그대로 남아 있으면 잡아낸다.

열을 아예 잘못 잡았거나 엔진이 통째로 실패하면 여기서 반드시 걸린다.
수백 건이 한꺼번에 남을 것이기 때문이다.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

#: 마스킹 후에 남아 있으면 안 되는 형태. 오탐을 줄이려고 확실한 것만 둔다.
RESIDUAL: dict[str, re.Pattern[str]] = {
    "phone": re.compile(r"(?<!\d)01[016789][\s.\-]?\d{3,4}[\s.\-]?\d{4}(?!\d)"),
    "rrn": re.compile(r"(?<!\d)\d{6}\s*-\s*[1-8]\d{6}(?!\d)"),
    "card_no": re.compile(r"(?<!\d)\d{4}(?:[\s\-]\d{4}){3}(?!\d)"),
    "email": re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+\.[A-Za-z]{2,}"),
    "ticket_no": re.compile(r"(?<!\d)\d{5}-\d{4}-\d{5}-\d{2}(?!\d)"),
}

NON_PII = re.compile(r"1544-7788|1588-7788")

#: 가린 글자 비율이 이보다 높으면 무언가 고장난 것으로 본다.
#: 예전에는 0.08 이었는데, 그 값으로는 정상적인 짧은 칸이 대량으로 걸린다.
#: '상대적으로 많이 가린 칸' 은 작업 전체 분포를 보고 runner 가 따로 표시한다.
DAMAGE_BROKEN = 0.50
#: 작업 안에서 가린 비율 상위 이 비율까지를 '과다 마스킹 의심' 으로 본다
DAMAGE_TOP_RATIO = 0.02
#: 띄어 쓴 숫자 13자리 — 주민번호를 쪼개 쓴 경우
SPLIT_DIGITS = re.compile(r"(?:\d\s+){9,}\d")

FLAG_RESIDUAL = "residual"        # 가려야 할 형태가 남음
FLAG_EMPTY = "no_detection"       # 탐지 0건인데 개인정보 단서가 보임
FLAG_OVER = "over_masked"         # 과다 마스킹 의심
FLAG_LOW_SCORE = "low_score"      # 확신도 낮은 Span 있음
FLAG_SPLIT = "split_digits"       # 쪼개 쓴 숫자 의심

#: 고유식별정보·금융정보 span 의 확신도 기준. 상세 화면에서 강조할 때 사용한다.
#: 엔진의 확신도 눈금에 달려 있다 — docs/ENGINE_SPEC.md 가 요구하는 대로
#: 비교 가능한 점수를 내야 이 값이 의미를 가진다.
ID_SCORE_MIN = 0.90

MUST_REVIEW_TYPES = frozenset({
    "rrn", "passport_no", "foreign_reg_no", "driver_lic_no",
    "disability_no", "card_no", "account_no",
})

#: 우선 확인할 근거가 있는 플래그.
MUST_FLAGS = (FLAG_RESIDUAL, FLAG_SPLIT)
#: 낮은 우선순위 플래그.
HINT_FLAGS = (FLAG_EMPTY, FLAG_OVER, FLAG_LOW_SCORE)


def needs_priority_review(flags: list[str], spans) -> bool:
    """기존 '반드시 검토' 기준을 현재 전체 목록의 우선 표시로 사용한다."""
    if any(flag in MUST_FLAGS for flag in flags):
        return True
    return any(
        span.type in MUST_REVIEW_TYPES and span.score < ID_SCORE_MIN
        for span in spans
    )

#: 탐지 0건인 칸에서 '그래도 뭔가 있어 보이는' 단서.
#: 단서가 있을 때만 탐지 결과를 상세 화면에서 강조한다.
CLUES: dict[str, re.Pattern[str]] = {
    # 7자리 이상 숫자 뭉치 — 전화·계좌·카드·승차권의 공통 모양
    "digits": re.compile(r"(?<!\d)\d[\d\s.\-]{5,}\d(?!\d)"),
    # 이메일 모양
    "at": re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+"),
    # 호칭 — 이름 바로 앞뒤에 붙는다
    "title": re.compile(r"[가-힣]{2,4}\s*(?:님|씨|과장|차장|부장|팀장|기사|역장|승무원)"),
    # 괄호 안 사람 이름 모양
    "paren": re.compile(r"[(\[][가-힣]{2,4}[)\]]"),
    # 주소 꼬리
    "addr": re.compile(r"[가-힣0-9]+(?:로|길)\s*\d|\d+동\s*\d+호|아파트"),
}


@dataclass
class VerifyResult:
    flags: list[str]
    residual: list[tuple[str, str]]   # (유형, 남은 값)
    reason: str
    clues: list[str] = field(default_factory=list)

    @property
    def needs_review(self) -> bool:
        return bool(self.flags)

    @property
    def must_fix(self) -> bool:
        """우선 확인할 근거가 있는지 반환한다."""
        return any(f in MUST_FLAGS for f in self.flags)


def find_clues(text: str) -> list[str]:
    """마스킹 후 텍스트에 남은 개인정보 단서. 탐지 0건 칸을 가릴 때 쓴다."""
    out = []
    body = text or ""
    for name, pat in CLUES.items():
        m = pat.search(body)
        if not m or NON_PII.search(m.group()):
            continue
        if name == "digits" and len(re.sub(r"\D", "", m.group())) < 7:
            continue
        out.append(name)
    return out


#: 확신도 검수 기본 기준. review_below 가 없을 때 모든 유형에 쓴다.
LOW_SCORE_DEFAULT = 0.60


def has_low_score(
    span_scores, review_below: dict[str, float] | None = None,
) -> bool:
    """기준보다 낮은 확신도의 span 이 있는지. 같은 값은 낮은 것으로 보지 않는다."""
    for typ, score in span_scores or ():
        limit = LOW_SCORE_DEFAULT if review_below is None else review_below.get(typ, LOW_SCORE_DEFAULT)
        if score < limit:
            return True
    return False


def verify_cell(
    original: str,
    masked: str,
    *,
    span_count: int,
    damage_ratio: float,
    span_scores: list[tuple[str, float]] | tuple = (),
    review_below: dict[str, float] | None = None,
) -> VerifyResult:
    """span_scores 는 (유형, 확신도) 목록이다.

    review_below 가 None 이면 모든 유형에 LOW_SCORE_DEFAULT(0.60)를 쓴다(기존 동작).
    값이 있으면 유형별 기준을 쓰고, 표에 없는 유형은 0.60 을 쓴다.
    기준과 같은 값은 플래그하지 않는다(score < 기준일 때만).
    """
    flags: list[str] = []
    residual: list[tuple[str, str]] = []

    text = masked or ""
    for typ, pat in RESIDUAL.items():
        for m in pat.finditer(text):
            if NON_PII.search(m.group()):
                continue
            residual.append((typ, m.group()))
    if residual:
        flags.append(FLAG_RESIDUAL)

    # 탐지 0건은 그 자체로 사유가 아니다. 단서가 보일 때만 플래그한다
    clues: list[str] = []
    if span_count == 0 and len(original or "") >= 20:
        clues = find_clues(text)
        if clues:
            flags.append(FLAG_EMPTY)

    if damage_ratio >= DAMAGE_BROKEN:
        flags.append(FLAG_OVER)

    if has_low_score(span_scores, review_below):
        flags.append(FLAG_LOW_SCORE)

    if SPLIT_DIGITS.search(text):
        flags.append(FLAG_SPLIT)

    return VerifyResult(
        flags=flags, residual=residual, clues=clues,
        reason=_reason(flags, residual, damage_ratio, clues),
    )


CLUE_LABELS = {
    "digits": "전화·계좌번호 같은 긴 숫자",
    "at": "이메일 주소 모양의 글자",
    "title": "님·씨·과장 같은 호칭",
    "paren": "괄호 안에 이름처럼 보이는 글자",
    "addr": "주소처럼 보이는 글자 (○○로 12, 동·호, 아파트 등)",
}


def _iga(text: str) -> str:
    """마지막 글자에 받침이 있으면 '이', 없으면 '가'. 한글이 아니면 '이'.

    끝에 붙은 괄호 설명은 읽을 때 빠지므로 무시한다."""
    last = re.sub(r"\s*\([^)]*\)\s*$", "", text).rstrip()[-1:]
    code = ord(last) - 0xAC00 if last else -1
    return "가" if 0 <= code < 11172 and code % 28 == 0 else "이"


def _reason(
    flags: list[str], residual: list[tuple[str, str]], damage: float,
    clues: list[str] | None = None,
) -> str:
    """검수 사유. 사유별로 묶어 세기 때문에 구체적인 수치를 넣지 않는다.

    수치를 넣으면 "가린 글자 비율이 21%", "25%", "30%" … 가 각각 다른 사유로
    집계되어 목록이 쓸모없어진다. 수치는 항목별 damage_ratio 로 따로 전달한다.
    """
    if FLAG_RESIDUAL in flags and residual:
        from ..engines.base import PII_LABELS

        typ = residual[0][0]
        label = PII_LABELS.get(typ, typ)
        return f"가렸는데도 {label}처럼 보이는 글자가 남아 있습니다. 빠뜨린 부분이 없는지 확인해 주세요."
    if FLAG_SPLIT in flags:
        return "숫자가 한 자씩 띄어 쓰여 있습니다. 주민번호 같은 정보를 쪼개 쓴 것일 수 있으니 확인해 주세요."
    if FLAG_OVER in flags:
        return "글자의 절반 이상이 가려졌습니다. 필요 이상으로 가려지지 않았는지 확인해 주세요."
    if FLAG_EMPTY in flags:
        names = " · ".join(CLUE_LABELS.get(c, c) for c in (clues or []))
        if names:
            return f"개인정보를 찾지 못했는데 {names}{_iga(names)} 있습니다. 놓친 것이 없는지 확인해 주세요."
        return "개인정보를 찾지 못했습니다. 놓친 것이 없는지 확인해 주세요."
    if FLAG_LOW_SCORE in flags:
        return "개인정보가 맞는지 모델이 확신하지 못한 부분이 있습니다. 제대로 가려졌는지 확인해 주세요."
    return ""
