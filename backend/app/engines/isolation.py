"""모델 팀 코드(vendor)를 이름 충돌 없이 불러오는 격리 로더.

vendor 파일은 서로를 `from engine import ...`, `from office_detection import candidates`
처럼 맨 이름(bare name)으로 import 한다. 그대로 sys.path 에 넣으면 `engine` 같은 흔한
이름이 다른 모듈과 부딪친다. 그래서
 - 각 파일을 비공개 패키지 이름(`_vocmask_vendor_<n>.<이름>`)으로 불러오고
 - 불러오는 동안과 매 탐지 호출 동안에만 맨 이름 별칭을 sys.modules 에 넣었다가
   원래 값으로 되돌린다(예외가 나도 되돌린다)
sys.modules 는 프로세스 전체가 함께 쓰므로 별칭을 거는 구간은 전역 락 하나로 묶는다.
탐지 중에 지연 import(`hybrid_spans` 안의 `from office_detection import ...`)가 있어도
별칭이 살아 있으므로 vendor 자신의 모듈을 찾는다.
"""
from __future__ import annotations

import importlib.util
import itertools
import sys
import threading
import types
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Sequence

#: 사무용 모델이 쓰는 맨 이름 모듈. 순서가 곧 실행 순서다(의존하는 쪽이 뒤).
OFFICE_MODULES: tuple[str, ...] = (
    "engine",
    "office_ticket_rules",
    "office_name_rules",
    "office_detection",
    "variants",
)

# 별칭 구간은 재진입 가능해야 한다(warmup 이 detect 를 부르는 경우).
_ALIAS_LOCK = threading.RLock()
_COUNTER = itertools.count(1)
_MISSING = object()


class VendorIsolation:
    """vendor 디렉터리 하나를 격리해 불러온다. 생성자는 경로만 저장한다."""

    def __init__(self, vendor_dir: str | Path, names: Sequence[str] = OFFICE_MODULES) -> None:
        self.vendor_dir = Path(vendor_dir)
        self.names = tuple(names)
        self.package = f"_vocmask_vendor_{next(_COUNTER)}"
        self.modules: dict[str, types.ModuleType] = {}

    @property
    def loaded(self) -> bool:
        return bool(self.modules)

    def load(self) -> dict[str, types.ModuleType]:
        """다섯 파일을 비공개 이름으로 실행한다. 이미 불러왔으면 그대로 돌려준다."""
        with _ALIAS_LOCK:
            if self.modules:
                return self.modules
            missing = [n for n in self.names if not (self.vendor_dir / f"{n}.py").is_file()]
            if missing:
                raise FileNotFoundError(
                    "모델 코드 파일이 없습니다: " + ", ".join(f"{n}.py" for n in missing)
                )
            pkg = types.ModuleType(self.package)
            pkg.__path__ = []  # 이름 공간 역할만 한다. 이 경로로 다른 모듈을 찾지 않는다
            created: dict[str, types.ModuleType] = {}
            for name in self.names:
                path = self.vendor_dir / f"{name}.py"
                spec = importlib.util.spec_from_file_location(f"{self.package}.{name}", path)
                if spec is None or spec.loader is None:
                    raise ImportError(f"모델 코드를 불러올 수 없습니다: {name}.py")
                created[name] = importlib.util.module_from_spec(spec)

            sys.modules[self.package] = pkg
            for name, module in created.items():
                sys.modules[f"{self.package}.{name}"] = module
            try:
                with self._aliases(created):
                    for name in self.names:
                        created[name].__spec__.loader.exec_module(created[name])  # type: ignore[union-attr]
            except BaseException:
                for name in created:
                    sys.modules.pop(f"{self.package}.{name}", None)
                sys.modules.pop(self.package, None)
                raise
            self.modules = created
            return self.modules

    @contextmanager
    def active(self) -> Iterator[dict[str, types.ModuleType]]:
        """맨 이름 별칭을 건 상태로 vendor 코드를 실행하는 구간."""
        if not self.modules:
            raise RuntimeError("vendor 모듈을 아직 불러오지 않았습니다")
        with self._aliases(self.modules):
            yield self.modules

    @staticmethod
    @contextmanager
    def _aliases(modules: dict[str, types.ModuleType]) -> Iterator[None]:
        with _ALIAS_LOCK:
            saved = {name: sys.modules.get(name, _MISSING) for name in modules}
            try:
                for name, module in modules.items():
                    sys.modules[name] = module
                yield
            finally:
                for name, original in saved.items():
                    if original is _MISSING:
                        sys.modules.pop(name, None)
                    else:
                        sys.modules[name] = original  # type: ignore[assignment]
