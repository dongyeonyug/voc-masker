"""스키마 버전과 마이그레이션 — app.db 와 작업 DB 공통.

버전은 SQLite `PRAGMA user_version` 에 둔다. 절차:
 1. 연결 직후, 스키마를 만들기 전에 user_version 과 테이블 존재 여부를 읽는다.
 2. version > LATEST 면 FutureSchemaError. 새 버전 프로그램이 만든 DB 는 건드리지 않는다.
 3. 테이블이 없는 새 DB 는 스키마를 만든 뒤 user_version = LATEST 만 기록한다(단계 미실행).
 4. 기존 DB(version < LATEST)는 단계마다 BEGIN IMMEDIATE → 단계 → user_version = n → COMMIT.
    app.db 는 시작 전에 `app.db.bak-v{version}` 으로 백업하고, 끝나면 VACUUM 후 백업을 지운다.
 5. 실패하면 ROLLBACK 하고 백업은 남긴 채 MigrationError 를 낸다(로그 이벤트 migration_failed).

ALTER 는 `PRAGMA table_info` 로 확인한 뒤 실행하므로 같은 단계를 두 번 돌려도 결과가 같다.
단계를 추가할 때는 목록 끝에 (version, 이름, 함수) 를 붙이면 된다.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

from ..jobs import errors as error_codes

log = logging.getLogger(__name__)


class SchemaError(RuntimeError):
    code = "E_SCHEMA"


class FutureSchemaError(SchemaError):
    """프로그램보다 새 버전이 만든 DB."""

    code = "E_SCHEMA_FUTURE"

    def __init__(self, message: str, *, version: int, latest: int) -> None:
        super().__init__(message)
        self.version = version
        self.latest = latest


class MigrationError(SchemaError):
    """단계 실행 실패. user_version 은 마지막으로 성공한 단계에 남는다."""

    code = "E_MIGRATION_FAILED"

    def __init__(self, message: str, *, version: int, failed_step: int,
                 backup: Path | None = None) -> None:
        super().__init__(message)
        self.version = version
        self.failed_step = failed_step
        self.backup = backup


@dataclass(frozen=True)
class Step:
    version: int
    name: str
    apply: Callable[[sqlite3.Connection], None]


# -- 공통 도구 ---------------------------------------------------------- #


def user_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def set_user_version(conn: sqlite3.Connection, version: int) -> None:
    conn.execute(f"PRAGMA user_version = {int(version)}")


def has_tables(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' LIMIT 1"
    ).fetchone()
    return row is not None


def table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return row is not None


def columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}


def add_column(conn: sqlite3.Connection, table: str, name: str, ddl: str) -> bool:
    """열이 없을 때만 추가한다. 추가했으면 True."""
    if name in columns(conn, table):
        return False
    conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{name}" {ddl}')
    return True


def latest(steps: Sequence[Step]) -> int:
    return steps[-1].version if steps else 0


def _check_steps(steps: Sequence[Step]) -> None:
    versions = [s.version for s in steps]
    if versions != list(range(1, len(versions) + 1)):
        raise ValueError(f"마이그레이션 단계 번호가 1부터 연속이어야 합니다: {versions}")


def check_future(conn: sqlite3.Connection, steps: Sequence[Step], what: str) -> int:
    """현재 버전을 돌려준다. 프로그램보다 새 버전이면 FutureSchemaError."""
    version = user_version(conn)
    top = latest(steps)
    if version > top:
        raise FutureSchemaError(
            f"{what} 스키마 v{version} 은 이 프로그램(v{top})보다 새 버전에서 만들어졌습니다",
            version=version, latest=top,
        )
    return version


def apply_steps(conn: sqlite3.Connection, steps: Sequence[Step], current: int,
                what: str, backup: Path | None = None) -> int:
    """current 보다 큰 단계를 순서대로 실행한다. 단계마다 별도 트랜잭션."""
    _check_steps(steps)
    previous_isolation = conn.isolation_level
    conn.isolation_level = None  # BEGIN/COMMIT 을 직접 관리한다
    try:
        for step in steps:
            if step.version <= current:
                continue
            try:
                conn.execute("BEGIN IMMEDIATE")
                step.apply(conn)
                set_user_version(conn, step.version)
                conn.execute("COMMIT")
            except Exception as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                log.error(
                    "migration_failed db=%s from=v%d step=v%d(%s) error=%s",
                    what, current, step.version, step.name, type(exc).__name__,
                    extra={"event": "migration_failed", "code": MigrationError.code,
                           "event_fields": {"db": "app" if what == "app.db" else "work",
                                            "at": step.version}},
                )
                raise MigrationError(
                    f"{what} 마이그레이션 v{step.version}({step.name}) 실패: {exc}",
                    version=current, failed_step=step.version, backup=backup,
                ) from exc
            log.info("migration db=%s v%d -> v%d (%s)", what, current, step.version, step.name,
                     extra={"event": "migration_applied",
                            "event_fields": {"db": "app" if what == "app.db" else "work",
                                             "from": current, "to": step.version}})
            current = step.version
    finally:
        conn.isolation_level = previous_isolation
    return current


# -- app.db ------------------------------------------------------------ #


def _app_v1(conn: sqlite3.Connection) -> None:
    """0.8.0 기준선. 바꿀 것이 없다."""


JOB_V2_COLUMNS: list[tuple[str, str]] = [
    ("phase", "VARCHAR(16)"),
    ("total_cells", "INTEGER NOT NULL DEFAULT 0"),
    ("done_cells", "INTEGER NOT NULL DEFAULT 0"),
    ("resumable", "BOOLEAN NOT NULL DEFAULT 0"),
    ("last_activity_at", "DATETIME"),
    ("first_download_at", "DATETIME"),
    ("purge_state", "VARCHAR(16) NOT NULL DEFAULT 'none'"),
    ("purge_attempts", "INTEGER NOT NULL DEFAULT 0"),
    ("purge_reason", "TEXT"),
    ("legacy", "BOOLEAN NOT NULL DEFAULT 0"),
]

JOB_UPLOAD_DDL = (
    "CREATE TABLE IF NOT EXISTS job_upload ("
    " job_id TEXT NOT NULL,"
    " upload_name TEXT NOT NULL,"
    " PRIMARY KEY (job_id, upload_name))"
)


def _app_v2(conn: sqlite3.Connection) -> None:
    """작업 진행·파기 상태 열과 job_upload 테이블."""
    if table_exists(conn, "job"):
        added = {name for name, ddl in JOB_V2_COLUMNS if add_column(conn, "job", name, ddl)}
        # 이 단계 전에 있던 작업은 모두 0.8.0 작업이다.
        if "legacy" in added:
            conn.execute("UPDATE job SET legacy = 1")
        if "purge_state" in added:
            conn.execute("UPDATE job SET purge_state = 'purged' WHERE purged_at IS NOT NULL")
    # 0.8.0 업로드 이름({uuid}_{n}_{원래이름})은 옮기지 않는다.
    conn.execute(JOB_UPLOAD_DDL)


def _app_v3(conn: sqlite3.Connection) -> None:
    """비식별화(S4). 원래 파일명·출력 파일명·오류 문구를 file#idx 와 오류 코드로 바꾼다.

    알 수 없는 오류 문구(0.8.0 의 '저장 실패: <사유>' 등)는 E_LEGACY 로 바꾼다.
    단계가 끝나면 migrate_app_db 가 VACUUM 으로 지운 페이지를 정리하고 백업을 지운다.
    """
    codes = sorted(error_codes.CODES)
    marks = ",".join("?" * len(codes))
    as_code = (
        "CASE WHEN error IS NULL OR error = '' THEN NULL"
        f" WHEN error IN ({marks}) THEN error ELSE '{error_codes.E_LEGACY}' END"
    )
    if table_exists(conn, "job_file"):
        conn.execute(
            "UPDATE job_file SET filename = 'file#' || idx,"
            " out_name = CASE WHEN out_name IS NULL OR out_name = '' THEN NULL"
            " ELSE 'file#' || idx END"
        )
        conn.execute(f"UPDATE job_file SET error = {as_code}", codes)
    if table_exists(conn, "job"):
        conn.execute(f"UPDATE job SET error = {as_code}", codes)


APP_STEPS: list[Step] = [
    Step(1, "baseline_0_8_0", _app_v1),
    Step(2, "job_progress_purge_upload", _app_v2),
    Step(3, "deidentify_names_errors", _app_v3),
]
APP_LATEST = 3
assert latest(APP_STEPS) == APP_LATEST


def app_backup_path(path: Path, version: int) -> Path:
    return path.with_name(f"{path.name}.bak-v{version}")


def migrate_app_db(path: Path, steps: Sequence[Step] | None = None) -> bool:
    """create_all 전에 부른다. 새 DB 면 True(스키마 생성 후 stamp_app_db 를 불러야 한다)."""
    steps = APP_STEPS if steps is None else steps
    conn = sqlite3.connect(path)
    try:
        version = check_future(conn, steps, "app.db")
        if not has_tables(conn):
            return True
        top = latest(steps)
        if version == top:
            return False
        # 지운 원문 페이지를 0 으로 덮는다(비식별화 단계 뒤 VACUUM 과 함께)
        conn.execute("PRAGMA secure_delete = ON")
        backup = app_backup_path(path, version)
        dst = sqlite3.connect(backup)
        try:
            conn.backup(dst)
        finally:
            dst.close()
        apply_steps(conn, steps, version, "app.db", backup=backup)
        try:
            conn.execute("VACUUM")
        except sqlite3.Error as exc:
            log.warning("app.db VACUUM 실패(백업 유지): %s", exc)
            return False
    finally:
        conn.close()
    # 이번 백업과, 예전에 실패해서 남았던 백업(원래 파일명이 들어 있다)을 함께 지운다
    backup.unlink(missing_ok=True)
    for old in path.parent.glob(f"{path.name}.bak-v*"):
        old.unlink(missing_ok=True)
    return False


def stamp_app_db(path: Path, steps: Sequence[Step] | None = None) -> None:
    """새로 만든 app.db 에 최신 버전을 기록한다."""
    steps = APP_STEPS if steps is None else steps
    conn = sqlite3.connect(path)
    try:
        set_user_version(conn, latest(steps))
        conn.commit()
    finally:
        conn.close()


# -- 작업 DB ----------------------------------------------------------- #


def _work_v1(conn: sqlite3.Connection) -> None:
    """예전 작업 DB 에 빠진 열(detection_status, must_review)."""
    if table_exists(conn, "cell"):
        add_column(conn, "cell", "detection_status", "TEXT NOT NULL DEFAULT 'unknown'")
    if table_exists(conn, "review"):
        add_column(conn, "review", "must_review", "INTEGER NOT NULL DEFAULT 0")


def _work_v2(conn: sqlite3.Connection) -> None:
    """meta `job_state` 도입. DDL 이 없는 표식 단계다."""


#: 검수 플래그 정규화(작업 DB v3). work_db.SCHEMA 도 이 DDL 을 쓴다.
#: ord 는 원래 JSON 배열 순서(화면 사유·라벨 순서가 바뀌지 않게).
REVIEW_FLAG_DDL = (
    "CREATE TABLE IF NOT EXISTS review_flag ("
    " cell_id INTEGER NOT NULL REFERENCES cell(id),"
    " ord     INTEGER NOT NULL,"
    " flag    TEXT    NOT NULL,"
    " PRIMARY KEY (cell_id, ord)) WITHOUT ROWID"
)
REVIEW_FLAG_INDEX = "CREATE INDEX IF NOT EXISTS ix_review_flag_flag ON review_flag (flag, cell_id)"

#: ALTER TABLE ... DROP COLUMN 을 지원하는 SQLite 버전
DROP_COLUMN_SQLITE = (3, 35, 0)


def _work_v3(conn: sqlite3.Connection) -> None:
    """review.flags(JSON 배열) → review_flag(cell_id, ord, flag) + flag 인덱스. 다 옮긴 뒤 review.flags 를 지운다.

    review 행은 그대로 둔다(INNER JOIN 과 review_summary.total 의미 유지).
    형식이 잘못된 flags 가 있으면 예외 → 단계 ROLLBACK, 원본(v2) 그대로 남는다.
    """
    if not table_exists(conn, "review"):
        return
    conn.execute(REVIEW_FLAG_DDL)
    conn.execute(REVIEW_FLAG_INDEX)
    if "flags" not in columns(conn, "review"):
        return
    # 오래된 SQLite 폴백으로 이미 옮긴 뒤(flags 가 전부 NULL)에는 다시 옮기지 않는다.
    # 다시 돌리면 NULL 을 빈 목록으로 읽어 이미 옮긴 플래그를 지워 버린다.
    migrated = conn.execute("SELECT COUNT(*) FROM review_flag").fetchone()[0]
    pending = conn.execute("SELECT COUNT(*) FROM review WHERE flags IS NOT NULL").fetchone()[0]
    if migrated and not pending:
        return
    conn.execute("DELETE FROM review_flag")  # 다시 돌려도 결과가 같다
    rows: list[tuple[int, int, str]] = []
    for cell_id, raw in conn.execute("SELECT cell_id, flags FROM review ORDER BY cell_id"):
        flags = json.loads(raw or "[]")
        if not isinstance(flags, list) or not all(isinstance(f, str) for f in flags):
            raise ValueError(f"review.flags 형식 오류 (cell_id={cell_id})")
        rows.extend((cell_id, i, f) for i, f in enumerate(flags))
    conn.executemany("INSERT INTO review_flag (cell_id, ord, flag) VALUES (?, ?, ?)", rows)
    if sqlite3.sqlite_version_info >= DROP_COLUMN_SQLITE:
        conn.execute('ALTER TABLE review DROP COLUMN "flags"')
    else:  # 오래된 SQLite: 열은 남기되 더는 읽거나 쓰지 않는다
        conn.execute("UPDATE review SET flags = NULL")


WORK_STEPS: list[Step] = [
    Step(1, "detection_status_must_review", _work_v1),
    Step(2, "job_state_meta", _work_v2),
    Step(3, "review_flag_normalize", _work_v3),
]
WORK_LATEST = 3
assert latest(WORK_STEPS) == WORK_LATEST


def prepare_work_db(conn: sqlite3.Connection, schema_sql: str,
                    steps: Sequence[Step] | None = None) -> None:
    """작업 DB 를 연 직후 부른다. 버전 확인 → 신규면 SCHEMA+LATEST / 기존이면 SCHEMA+단계."""
    steps = WORK_STEPS if steps is None else steps
    try:
        version = check_future(conn, steps, "작업 DB")
    except FutureSchemaError as exc:
        raise FutureSchemaError(
            f"새 버전에서 만든 작업입니다 ({exc})", version=exc.version, latest=exc.latest
        ) from None
    fresh = not has_tables(conn)
    conn.executescript(schema_sql)
    if fresh:
        set_user_version(conn, latest(steps))
        conn.commit()
        return
    if version < latest(steps):
        apply_steps(conn, steps, version, "작업 DB")
