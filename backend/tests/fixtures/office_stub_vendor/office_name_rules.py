"""테스트용 스텁."""
from engine import Span


def refine(text, model_names, threshold=.8):
    return [Span(s.start, s.end, 'name', s.score, s.source + '+name_boundary') for s in model_names]
