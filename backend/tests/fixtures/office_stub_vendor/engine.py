"""테스트용 스텁: 모델 팀 engine.py 의 모양만 흉내 낸다(torch 없음)."""
import re
from dataclasses import dataclass

VENDOR_MARK = "office-stub"
TYPES = ['name', 'address', 'email', 'phone', 'ticket_no']


@dataclass(frozen=True)
class Span:
    start: int
    end: int
    type: str
    score: float = 1.0
    source: str = 'rule'


def rules(text):
    return [Span(m.start(), m.end(), 'phone', 1.0, 'rule')
            for m in re.finditer(r'01[016789]-\d{3,4}-\d{4}', text)]


def resolve(spans, text_length):
    ordered = sorted({s for s in spans if 0 <= s.start < s.end <= text_length},
                     key=lambda s: (s.start, -s.end))
    out = []
    for s in ordered:
        if out and s.start < out[-1].end:
            continue
        out.append(s)
    return out


class Masker:
    def hybrid_spans(self, text):
        return rules(text)

    def detect(self, text):
        return resolve(self.hybrid_spans(text), len(text))
