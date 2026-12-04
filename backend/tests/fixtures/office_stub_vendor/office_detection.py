"""테스트용 스텁: 실제와 같이 탐지 시점에 지연 import 되는 후처리."""
from engine import Span, resolve
from office_name_rules import refine
from office_ticket_rules import improved_rules


def candidates(text, raw, thresholds):
    model = [s for s in raw if s.score >= thresholds.get(s.type, float('-inf'))]
    names = refine(text, [s for s in model if s.type == 'name'])
    other = [s for s in model if s.type != 'name']
    return resolve(other + improved_rules(text) + names, len(text))
