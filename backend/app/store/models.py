"""영구 DB(app.db) — 개인정보가 들어가지 않는다.

여기에는 "언제 몇 건을 처리했고 유형별로 몇 개를 가렸는지"만 남는다.
가명정보 처리 가이드라인이 요구하는 처리 기록이 이것이다. 작업 DB를 파기해도 남는다.

SQLAlchemy로 추상화한 이유: 사내 표준 DBMS를 쓰라는 요구가 나오면
접속 문자열만 바꿔 전환할 수 있어야 한다. SQLite 전용 기능은 쓰지 않는다.
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import (
    Boolean, DateTime, Float, ForeignKey, Integer, String, Text,
    create_engine, event, text,
)
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker
from sqlalchemy.types import TypeDecorator

from . import migrations
from .migrations import FutureSchemaError, MigrationError  # noqa: F401  (호출부에서 잡는다)

log = logging.getLogger(__name__)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class UTCDateTime(TypeDecorator):
    """UTC 로 저장하고 UTC-aware 로 돌려주는 시각 열.

    저장 형식은 기존 DateTime 과 같다(UTC 벽시계, tz 없음). naive 값은 시간대를
    알 수 없으므로 받지 않는다.
    """

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("UTCDateTime 에는 시간대가 있는 datetime 만 넣을 수 있습니다")
        return value.astimezone(timezone.utc).replace(tzinfo=None)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class Base(DeclarativeBase):
    pass


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


class EngineRecord(Base):
    """models/ 에서 발견한 엔진. 평가 점수는 M4에서 채운다."""

    __tablename__ = "engine"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    version: Mapped[str] = mapped_column(String(32), default="?")
    adapter: Mapped[str] = mapped_column(String(32), default="")
    path: Mapped[str] = mapped_column(Text, default="")
    types_json: Mapped[str] = mapped_column(Text, default="[]")
    registered_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    available: Mapped[bool] = mapped_column(Boolean, default=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    eval_recall: Mapped[float | None] = mapped_column(Float, nullable=True)
    eval_precision: Mapped[float | None] = mapped_column(Float, nullable=True)
    eval_ms_per_cell: Mapped[float | None] = mapped_column(Float, nullable=True)
    eval_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Job(Base):
    __tablename__ = "job"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    # queued | running | paused | done | failed | cancelled

    engine_name: Mapped[str] = mapped_column(String(128), default="")
    engine_version: Mapped[str] = mapped_column(String(32), default="")
    app_version: Mapped[str] = mapped_column(String(32), default="")
    mask_style: Mapped[str] = mapped_column(String(16), default="token")

    file_count: Mapped[int] = mapped_column(Integer, default=0)
    skipped_count: Mapped[int] = mapped_column(Integer, default=0)
    row_count: Mapped[int] = mapped_column(Integer, default=0)
    cell_count: Mapped[int] = mapped_column(Integer, default=0)
    span_count: Mapped[int] = mapped_column(Integer, default=0)
    edit_count: Mapped[int] = mapped_column(Integer, default=0)
    flagged_count: Mapped[int] = mapped_column(Integer, default=0)

    elapsed_ms: Mapped[int] = mapped_column(Integer, default=0)
    purged_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    # v2 (migrations._app_v2 와 같은 열)
    phase: Mapped[str | None] = mapped_column(String(16), nullable=True)
    total_cells: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    done_cells: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    resumable: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    last_activity_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    first_download_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    purge_state: Mapped[str] = mapped_column(String(16), default="none", server_default=text("'none'"))
    # none | pending | purged
    purge_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    purge_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    legacy: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))

    files: Mapped[list["JobFile"]] = relationship(back_populates="job", cascade="all, delete-orphan")
    stats: Mapped[list["JobStat"]] = relationship(back_populates="job", cascade="all, delete-orphan")


class JobFile(Base):
    __tablename__ = "job_file"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[str] = mapped_column(ForeignKey("job.id"), index=True)
    idx: Mapped[int] = mapped_column(Integer, default=0)
    filename: Mapped[str] = mapped_column(Text, default="")
    sheet: Mapped[str] = mapped_column(Text, default="")
    rows: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    # pending | running | done | skipped
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    out_name: Mapped[str | None] = mapped_column(Text, nullable=True)

    job: Mapped[Job] = relationship(back_populates="files")


class JobStat(Base):
    """유형별 탐지 수. 개인정보가 아니라 집계치다."""

    __tablename__ = "job_stat"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[str] = mapped_column(ForeignKey("job.id"), index=True)
    type: Mapped[str] = mapped_column(String(32), default="")
    count: Mapped[int] = mapped_column(Integer, default=0)

    job: Mapped[Job] = relationship(back_populates="stats")


class JobUpload(Base):
    """작업이 참조하는 업로드. uploads/ 아래 파일 이름만 둔다(경로·원래 파일명 금지)."""

    __tablename__ = "job_upload"
    job_id: Mapped[str] = mapped_column(Text, primary_key=True)
    upload_name: Mapped[str] = mapped_column(Text, primary_key=True)


class Audit(Base):
    """처리 기록. 감사 근거이므로 작업 DB를 파기해도 남는다."""

    __tablename__ = "audit"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    job_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    action: Mapped[str] = mapped_column(String(32), default="")
    detail: Mapped[str] = mapped_column(Text, default="")


# --------------------------------------------------------------------- #


def _sqlite_file(url: str) -> Path | None:
    """마이그레이션 대상 SQLite 파일 경로. 대상이 아니면 None."""
    u = make_url(url)
    if u.get_backend_name() != "sqlite":
        log.info("SQLite 가 아니라 스키마 마이그레이션을 건너뜁니다 (%s)", u.get_backend_name())
        return None
    db = u.database
    if not db or db == ":memory:" or db.startswith("file:"):
        return None
    return Path(db)


def make_session_factory(url: str):
    """SQLite면 로컬 파일만 허용한다. 네트워크 경로는 DB가 손상된다.

    create_all 전에 버전을 확인하고 마이그레이션한다. 미래 버전이면 FutureSchemaError,
    단계 실패면 MigrationError 를 낸다(호출부가 startup_problems 로 옮긴다).
    """
    db_path = _sqlite_file(url)
    fresh = migrations.migrate_app_db(db_path) if db_path is not None else False
    engine = create_engine(url, future=True)
    if engine.dialect.name == "sqlite":
        # 지운 행(원래 파일명 등)이 빈 페이지에 남지 않게 덮어쓴다(S4)
        @event.listens_for(engine, "connect")
        def _secure_delete(dbapi_conn, _record):
            cur = dbapi_conn.cursor()
            try:
                cur.execute("PRAGMA secure_delete = ON")
            finally:
                cur.close()
    Base.metadata.create_all(engine)
    if fresh:
        migrations.stamp_app_db(db_path)
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)


def make_readonly_session_factory(url: str):
    """스키마 문제로 쓰기를 거부할 때 쓰는 읽기 전용 세션. 파일을 만들지 않는다."""
    db_path = _sqlite_file(url)
    if db_path is None:
        return sessionmaker(bind=create_engine(url, future=True), expire_on_commit=False, future=True)
    uri = db_path.resolve().as_uri() + "?mode=ro"
    engine = create_engine(
        "sqlite://", future=True,
        creator=lambda: sqlite3.connect(uri, uri=True, check_same_thread=False),
    )
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)
