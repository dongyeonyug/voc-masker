"""테스트용 스텁."""
import re
from engine import rules, Span


def improved_rules(text):
    extra = [Span(m.start(), m.end(), 'ticket_no', 1.0, 'ticket_format')
             for m in re.finditer(r'\d{5}-\d{4}-\d{5}-\d{2}', text)]
    return rules(text) + extra
