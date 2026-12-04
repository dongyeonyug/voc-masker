"""Span 목록을 적용해 마스킹된 텍스트를 만든다.

마스킹된 텍스트는 저장하지 않는다. 원본 + Span 만 보관하고 필요할 때 만든다.
이유
 - 검수에서 추가·해제하면 결과가 바뀐다. 저장해두면 불일치가 생긴다
 - 표기 방식(토큰 / 기호)을 바꿀 때 재처리가 필요 없다
"""
from __future__ import annotations

from dataclasses import dataclass

from ..engines.base import PII_LABELS, Span, resolve_overlaps

STYLE_TOKEN = "token"     # 제 번호 [전화번호] 입니다
STYLE_BLOCK = "block"     # 제 번호 ███ 입니다

BLOCK_CHAR = "█"


@dataclass
class MaskResult:
    text: str
    masked_chars: int
    applied: int
    original_len: int = 0

    @property
    def damage_ratio(self) -> float:
        """원문 대비 가린 글자 비율.

        분모는 반드시 원문 길이다. 토큰 치환은 길이를 줄이므로
        마스킹된 텍스트 길이로 나누면 비율이 부풀려진다.
        """
        total = self.original_len or len(self.text) or 1
        return self.masked_chars / total


def apply_spans(
    text: str,
    spans: list[Span],
    *,
    style: str = STYLE_TOKEN,
) -> MaskResult:
    """원문에 Span을 적용한다. 가린 구간 외에는 한 글자도 바꾸지 않는다."""
    if not text:
        return MaskResult("", 0, 0, 0)
    if not spans:
        return MaskResult(text, 0, 0, len(text))

    ordered = resolve_overlaps(spans)
    out: list[str] = []
    cursor = 0
    masked_chars = 0

    for s in ordered:
        start = max(0, min(s.start, len(text)))
        end = max(start, min(s.end, len(text)))
        if end <= cursor:
            continue
        start = max(start, cursor)
        out.append(text[cursor:start])
        out.append(_token(s, end - start, style))
        masked_chars += end - start
        cursor = end

    out.append(text[cursor:])
    return MaskResult("".join(out), masked_chars, len(ordered), len(text))


def _token(span: Span, width: int, style: str) -> str:
    if style == STYLE_BLOCK:
        return BLOCK_CHAR * max(3, min(width, 12))
    label = PII_LABELS.get(span.type, span.type)
    return f"[{label}]"


def highlight_payload(text: str, spans: list[Span]) -> list[dict]:
    """검수 화면용. 원문을 일반 구간과 Span 구간으로 쪼갠 조각 목록."""
    if not text:
        return []
    ordered = resolve_overlaps(spans)
    pieces: list[dict] = []
    cursor = 0
    for s in ordered:
        if s.start > cursor:
            pieces.append({"kind": "text", "text": text[cursor:s.start]})
        pieces.append(
            {
                "kind": "span",
                "text": text[s.start:s.end],
                "type": s.type,
                "label": PII_LABELS.get(s.type, s.type),
                "score": s.score,
                "start": s.start,
                "end": s.end,
            }
        )
        cursor = s.end
    if cursor < len(text):
        pieces.append({"kind": "text", "text": text[cursor:]})
    return pieces
