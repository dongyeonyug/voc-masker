"""열 성격 판정 — 열 이름을 읽지 않는다.

이유: 실제 민원 엑셀의 열 이름은 예측할 수 없다 (본문 / 민원내용 / QSTN_CN / 컬럼7).
머리글이 1행이 아닐 수도 있고 병합되어 있을 수도 있다.
그래서 값들의 길이와 중복도, 셀 타입만 본다.

판정이 틀렸을 때 안전한 방향으로 기울인다.
 - 자유 텍스트를 건너뛰면 개인정보가 안 가려진다 (사고)
 - 분류 열을 검사하면 시간만 더 든다 (불편)
따라서 애매하면 자유 텍스트로 본다.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime

#: 이 길이 미만이고 중복이 많으면 분류·코드 열로 본다
CODE_MAX_AVG = 8.0
CODE_MAX_DISTINCT = 0.20
#: 날짜·숫자 셀 비중이 이보다 크면 건너뛴다
NUMERIC_SKIP_RATIO = 0.80
#: 판정에 쓰는 표본 수
SAMPLE_SIZE = 400
#: 이 미만이면 판정할 표본이 모자란다
MIN_SAMPLE = 5
#: 가장 긴 값이 이보다 짧으면 자유 텍스트로 보지 않는다.
#: 전화·이메일·주민번호·주소·승차권번호는 모두 이보다 길다.
MIN_MAX_LEN = 12
#: 이름 열로 추정하려면 값이 이 정도는 서로 달라야 한다 (분류 열과 구분)
STRUCTURED_MIN_DISTINCT = 0.30

KOREAN_NAME = re.compile(r"^[가-힣]{2,4}$")
PHONE_LIKE = re.compile(r"^01[016789][\s.\-]?\d{3,4}[\s.\-]?\d{4}$")
EMAIL_LIKE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

VERDICT_FREETEXT = "freetext"   # 모델로 내용을 검사한다
VERDICT_SKIP = "skip"           # 검사하지 않는다


@dataclass
class ColumnProfile:
    col_key: str                 # 엑셀 열 문자 (A, B, C…)
    col_index: int               # 1부터
    header_guess: str = ""       # 참고용으로만 보관. 판정에 쓰지 않는다
    sample_count: int = 0
    non_empty: int = 0
    avg_len: float = 0.0
    max_len: int = 0
    distinct_ratio: float = 0.0
    numeric_ratio: float = 0.0
    verdict: str = VERDICT_SKIP
    reason: str = ""
    #: 내용으로 추정한 정형 개인정보 열 (경고용. 처리하지는 않는다)
    structured_pii: str | None = None
    flags: list[str] = field(default_factory=list)
    #: 속한 양식 그룹 (머리글이 같은 파일들). grouping.apply_groups 가 채운다
    group: str | None = None

    def to_dict(self) -> dict:
        return {
            "col_key": self.col_key,
            "col_index": self.col_index,
            "header_guess": self.header_guess,
            "avg_len": round(self.avg_len, 1),
            "max_len": self.max_len,
            "distinct_ratio": round(self.distinct_ratio, 3),
            "numeric_ratio": round(self.numeric_ratio, 3),
            "verdict": self.verdict,
            "reason": self.reason,
            "structured_pii": self.structured_pii,
            "group": self.group,
            "pooled": "pooled" in self.flags,
            "manual": "manual" in self.flags,
        }


def profile_column(
    col_key: str,
    col_index: int,
    values: list[object],
    *,
    header_guess: str = "",
) -> ColumnProfile:
    """한 열의 값 목록으로 성격을 판정한다."""
    p = ColumnProfile(col_key=col_key, col_index=col_index, header_guess=header_guess)

    sample = values[:SAMPLE_SIZE]
    p.sample_count = len(sample)
    if not sample:
        p.reason = "값이 없습니다"
        return p

    numeric = 0
    texts: list[str] = []
    for v in sample:
        if v is None or (isinstance(v, str) and not v.strip()):
            continue
        if isinstance(v, (int, float, datetime, date)) and not isinstance(v, bool):
            numeric += 1
            continue
        texts.append(str(v).strip())

    p.non_empty = numeric + len(texts)
    if p.non_empty == 0:
        p.reason = "값이 비어 있습니다"
        return p

    p.numeric_ratio = numeric / p.non_empty

    if not texts:
        p.verdict = VERDICT_SKIP
        p.reason = "숫자·날짜 형식 셀입니다"
        return p

    p.avg_len = sum(len(t) for t in texts) / len(texts)
    p.max_len = max(len(t) for t in texts)
    p.distinct_ratio = len(set(texts)) / len(texts)
    p.structured_pii = _guess_structured(texts, p.distinct_ratio)

    # --- 판정 ------------------------------------------------------- #
    if p.non_empty < MIN_SAMPLE:
        p.verdict = VERDICT_SKIP
        p.reason = f"값이 {p.non_empty}건뿐이라 판정할 수 없습니다"
        p.flags.append("insufficient_sample")
        return p

    if p.numeric_ratio >= NUMERIC_SKIP_RATIO:
        p.verdict = VERDICT_SKIP
        p.reason = f"숫자·날짜 셀이 {p.numeric_ratio:.0%}입니다"
        return p

    if p.max_len < MIN_MAX_LEN:
        p.verdict = VERDICT_SKIP
        p.reason = f"가장 긴 값이 {p.max_len}자 — 자유 텍스트가 아닙니다"
        return p

    if p.avg_len < CODE_MAX_AVG and p.distinct_ratio < CODE_MAX_DISTINCT:
        p.verdict = VERDICT_SKIP
        p.reason = (
            f"평균 {p.avg_len:.0f}자, 값이 {len(set(texts))}종류뿐 — 분류·코드 열로 봅니다"
        )
        return p

    if p.structured_pii and p.avg_len < 25:
        # 신청인명·연락처처럼 칸이 정해진 개인정보 열.
        # 이 도구의 범위가 아니므로 처리하지 않고 경고만 남긴다.
        p.verdict = VERDICT_SKIP
        p.reason = "정형 개인정보 열로 보입니다 — 처리하지 않고 경고합니다"
        p.flags.append("structured_pii")
        return p

    p.verdict = VERDICT_FREETEXT
    if p.avg_len >= 40:
        p.reason = f"평균 {p.avg_len:.0f}자 — 자유 텍스트입니다"
    else:
        p.reason = (
            f"평균 {p.avg_len:.0f}자이지만 값이 모두 달라 자유 텍스트로 봅니다"
        )
        p.flags.append("ambiguous")
    return p


def _guess_structured(texts: list[str], distinct_ratio: float) -> str | None:
    """값 대부분이 한 가지 개인정보 형태면 그 유형을 돌려준다. 경고에만 쓴다."""
    n = len(texts)
    if n < MIN_SAMPLE:
        return None
    # (유형, 패턴, 최소 고유값 비율, 최소 표본)
    # 이름은 분류 열(홈페이지·앱·전화·방문)과 글자 수가 같아서, 값이 서로 다른지와
    # 표본이 충분한지까지 봐야 구분된다. 항목이 5개뿐인 코드표는 전부 서로 다르다.
    checks = (
        ("name", KOREAN_NAME, STRUCTURED_MIN_DISTINCT, 10),
        ("phone", PHONE_LIKE, 0.0, MIN_SAMPLE),
        ("email", EMAIL_LIKE, 0.0, MIN_SAMPLE),
    )
    for typ, pat, min_distinct, min_n in checks:
        if n < min_n or distinct_ratio < min_distinct:
            continue
        hits = sum(1 for t in texts if pat.match(t))
        if hits / n >= 0.70:
            return typ
    return None
