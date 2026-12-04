"""오류 코드표 — app.db(job.error, job_file.error)와 파일 로그에는 코드만 남긴다.

예외 문자열에는 경로나 원래 파일명이 섞일 수 있으므로 저장하지도 화면에 보이지도 않는다.
화면에는 아래 사용자 문구를 쓴다. 문구에는 일반적인 해결 힌트를 넣는다(진단 문구 대신).
"""
from __future__ import annotations

E_ENGINE_LOAD = "E_ENGINE_LOAD"
E_ENGINE_RUN = "E_ENGINE_RUN"
E_NO_CELLS = "E_NO_CELLS"
E_NO_TEXT_COLUMNS = "E_NO_TEXT_COLUMNS"
E_READ = "E_READ"
E_WRITE = "E_WRITE"
E_INTERRUPTED = "E_INTERRUPTED"
E_UNKNOWN = "E_UNKNOWN"
E_LEGACY = "E_LEGACY"
E_PURGE_PARTIAL = "E_PURGE_PARTIAL"

MESSAGES: dict[str, str] = {
    E_ENGINE_LOAD: "모델을 불러오지 못했습니다. 모델 폴더의 파일이 모두 있는지 확인해 주세요.",
    E_ENGINE_RUN: "개인정보 탐지 엔진 실행에 실패했습니다. 탐지 없음과 구분하여 작업을 중단했습니다.",
    E_NO_CELLS: "처리할 셀이 없습니다. 제목·본문이 들어 있는 엑셀인지 확인하거나, 열 판정을 직접 지정해 주세요.",
    E_NO_TEXT_COLUMNS: "자유 텍스트 열을 찾지 못했습니다",
    E_READ: "엑셀 파일을 읽지 못했습니다. 파일이 손상되었거나 암호가 걸려 있거나 다른 프로그램에서 열려 있을 수 있습니다.",
    E_WRITE: "결과 파일을 저장하지 못했습니다. 파일이 다른 프로그램에서 열려 있을 수 있습니다.",
    E_INTERRUPTED: "프로그램이 종료되어 중단되었습니다",
    E_UNKNOWN: "알 수 없는 오류로 작업을 마치지 못했습니다. 다시 시도해 주세요.",
    E_LEGACY: "이전 버전에서 기록된 오류입니다",
    E_PURGE_PARTIAL: "일부 파일을 지우지 못했습니다. 다음 정리 때 다시 시도합니다.",
}

CODES = frozenset(MESSAGES)


def message(code: str | None) -> str | None:
    """코드의 사용자 문구. None 은 None."""
    if code is None:
        return None
    return MESSAGES.get(code, MESSAGES[E_UNKNOWN])


def normalize(value: str | None, unknown: str = E_UNKNOWN) -> str | None:
    """저장할 값을 코드로. 코드표에 없는 문자열은 unknown 으로 바꾼다."""
    if value is None or value == "":
        return None
    return value if value in CODES else unknown


class JobError(RuntimeError):
    """코드가 붙은 작업 오류. str() 은 사용자 문구다."""

    def __init__(self, code: str) -> None:
        super().__init__(message(code))
        self.code = code


def code_of(exc: BaseException) -> str:
    """예외에서 코드를 꺼낸다. 코드표에 없으면 E_UNKNOWN."""
    code = getattr(exc, "code", None)
    return code if isinstance(code, str) and code in CODES else E_UNKNOWN
