"""작업 번호 검증.

작업 번호는 파일 경로(work/<id>.db, outputs/<id>/)에 그대로 쓰인다.
'..' 같은 값이 들어오면 data 디렉터리 밖을 지울 수 있으므로 형식을 먼저 확인한다.
"""
from __future__ import annotations

import re
from pathlib import Path

# JobRunner.create 가 만드는 형식: 20261012_013000_ab12
JOB_ID_RE = re.compile(r"^\d{8}_\d{6}_[0-9a-f]{4}$", re.ASCII)


def is_job_id(s: object) -> bool:
    return isinstance(s, str) and JOB_ID_RE.fullmatch(s) is not None


def validate_job_id(s: object) -> str:
    if not is_job_id(s):
        raise ValueError("잘못된 작업 번호")
    return s  # type: ignore[return-value]


def inside(base: Path, *parts: str) -> Path:
    """base 바로 아래의 경로를 돌려준다. 벗어나면 ValueError."""
    root = Path(base).resolve()
    target = root.joinpath(*parts).resolve()
    if target.parent != root:
        raise ValueError("허용되지 않은 경로")
    return target
