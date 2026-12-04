"""경로와 설정. 설치 형태(개발 / PyInstaller 번들)를 모두 다룬다."""
from __future__ import annotations

import os
import sys
from pathlib import Path

APP_VERSION = "0.8.0"          # 파일별 전체 항목 검수 화면
APP_NAME = "민원 개인정보 마스킹"

#: 한 번에 엔진에 넘기는 셀 수
BATCH_SIZE = 16
#: 보관 정책의 기본값(일). 실제 정책은 app.db settings 'retention' 에 있다(jobs/retention.py)
PURGE_AFTER_DAYS = 7
#: 보관 정책 정리(sweep) 주기 기본값(초). VOCMASK_SWEEP_INTERVAL 로 바꾼다
SWEEP_INTERVAL = 60.0


#: 고정 양식(제목·질문 열이 모두 있는 양식)의 열 머리글 별칭. VOCMASK_FIXED_FORM=0 이면 끈다
FIXED_FORM = {
    "title": frozenset({
        "제목", "민원제목", "민원건명", "건명", "타이틀", "문의제목", "상담제목",
        "sbjt", "title", "subject",
    }),
    "question": frozenset({
        "질문", "민원내용", "내용", "본문", "민원본문", "문의내용", "상담내용", "질의내용", "요청내용",
        "qstn_cn", "content", "contents", "context", "body", "question",
    }),
}


def fixed_form_enabled() -> bool:
    return os.environ.get("VOCMASK_FIXED_FORM", "1").strip().lower() not in ("0", "false", "no", "off")


def sweep_interval() -> float:
    try:
        value = float(os.environ.get("VOCMASK_SWEEP_INTERVAL", SWEEP_INTERVAL))
    except ValueError:
        return SWEEP_INTERVAL
    return value if value > 0 else SWEEP_INTERVAL


def is_frozen() -> bool:
    return getattr(sys, "frozen", False)


def base_dir() -> Path:
    """프로그램이 설치된 폴더. 사용자가 파일을 넣는 기준(models/ 등)."""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def resource_dir() -> Path:
    """번들에 함께 넣은 읽기 전용 자원(프론트 빌드 결과 등)의 위치.

    PyInstaller 는 datas 를 실행 파일 옆이 아니라 임시 추출 경로(_MEIPASS)나
    _internal 폴더에 둔다. base_dir() 로 찾으면 번들에서 화면이 안 뜬다.
    """
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass).resolve()
    return base_dir()


def data_dir() -> Path:
    """DB·작업 파일·산출물을 두는 폴더. 쓰기 가능해야 한다."""
    env = os.environ.get("VOCMASK_DATA_DIR")
    if env:
        return Path(env).expanduser().resolve()
    if is_frozen():
        # 설치 폴더(Program Files)는 쓰기가 막힐 수 있으므로 사용자 폴더에 둔다
        root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local/share")
        return (root / "voc-masker").resolve()
    return (base_dir() / "data").resolve()


def log_dir(data: Path | None = None) -> Path:
    """파일 로그 폴더. VOCMASK_LOG_DIR > Windows %LOCALAPPDATA%\\voc-masker\\logs > 데이터 폴더/logs.

    VOCMASK_DATA_DIR 로 데이터 폴더를 지정했으면(테스트 등) 로그도 그 아래에 둔다.
    """
    env = os.environ.get("VOCMASK_LOG_DIR")
    if env:
        return Path(env).expanduser().resolve()
    local = os.environ.get("LOCALAPPDATA")
    if os.name == "nt" and local and not os.environ.get("VOCMASK_DATA_DIR") and data is None:
        return (Path(local) / "voc-masker" / "logs").resolve()
    return ((data or data_dir()) / "logs").resolve()


def models_dir() -> Path:
    env = os.environ.get("VOCMASK_MODELS_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return (base_dir() / "models").resolve()


def frontend_dir() -> Path:
    env = os.environ.get("VOCMASK_FRONTEND_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return (resource_dir() / "frontend" / "dist").resolve()


def is_network_path(path: Path) -> bool:
    """SMB·NFS 경로 여부. SQLite 파일 잠금이 깨져 DB가 손상될 수 있다."""
    text = str(path)
    if text.startswith("\\\\") or text.startswith("//"):
        return True
    # macOS가 SMB 공유를 올리는 위치
    if text.startswith("/Volumes/") and not text.startswith("/Volumes/Macintosh"):
        return True
    if text.startswith("/mnt/") or text.startswith("/media/"):
        return True
    return False


class Paths:
    def __init__(self) -> None:
        self.data = data_dir()
        self.uploads = self.data / "uploads"
        self.work = self.data / "work"
        self.outputs = self.data / "outputs"
        self.app_db = self.data / "app.db"
        #: None 이면 log_dir(self.data) 를 쓴다(테스트가 data 를 바꾸면 따라간다)
        self.logs: Path | None = None
        self.models = models_dir()
        self.frontend = frontend_dir()

    def ensure(self) -> None:
        for p in (self.data, self.uploads, self.work, self.outputs):
            p.mkdir(parents=True, exist_ok=True)

    @property
    def app_db_url(self) -> str:
        return f"sqlite:///{self.app_db}"

    def check(self) -> list[str]:
        """시작할 때 거를 문제들. 비어 있으면 정상."""
        problems: list[str] = []
        if is_network_path(self.data) and not os.environ.get("VOCMASK_ALLOW_NETWORK_PATH"):
            problems.append(
                f"데이터 폴더가 네트워크 경로입니다: {self.data}\n"
                "공유 드라이브에서는 DB가 손상될 수 있습니다. 로컬 디스크를 지정해 주세요."
            )
        try:
            self.ensure()
            probe = self.data / ".write_test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
        except Exception as exc:
            problems.append(f"데이터 폴더에 쓸 수 없습니다: {self.data} ({exc})")
        return problems


PATHS = Paths()
