"""테스트용 스텁: variants.Office 의 생성자 시그니처와 지연 import 를 흉내 낸다."""
import re
import sys
import time
from engine import Masker, Span

#: 생성자 호출 기록(스파이). 테스트가 params 전달을 확인한다.
CALLS = []


class Office(Masker):
    def __init__(self, model_dir, threads=4, model_min_score=0., batch_size=1, interop_threads=1,
                 require_compiled=True, type_thresholds=None, cpu_isa_cap=None, require_cpu_build=True):
        CALLS.append(dict(model_dir=model_dir, threads=threads, model_min_score=model_min_score,
                          batch_size=batch_size, interop_threads=interop_threads,
                          require_compiled=require_compiled, type_thresholds=type_thresholds,
                          cpu_isa_cap=cpu_isa_cap, require_cpu_build=require_cpu_build))
        self.type_thresholds = type_thresholds
        self._current = None

    def model_spans(self, text):
        if 'BOOM' in text:
            raise RuntimeError('stub model failure')
        # 공유 상태 + 짧은 대기: 직렬화가 안 되면 다른 스레드의 텍스트와 섞인다
        self._current = text
        time.sleep(0.001)
        cur = self._current
        found = [Span(m.start(), m.end(), 'name', 1.7, 'model')
                 for m in re.finditer(r'[가-힣]{3}(?=님)', cur)]
        found += [Span(m.start(), m.end(), 'email', -0.25, 'model')
                  for m in re.finditer(r'[\w.]+@[\w.]+\w', cur)]
        return found

    def hybrid_spans(self, text):
        if sys.modules.get('engine') is None or getattr(sys.modules['engine'], 'Span', None) is not Span:
            raise RuntimeError('engine alias is not active during detect')
        if self.type_thresholds is None:
            return super().hybrid_spans(text)
        from office_detection import candidates
        return candidates(text, self.model_spans(text), self.type_thresholds)
