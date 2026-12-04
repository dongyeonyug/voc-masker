"""작업 DB — 개인정보가 들어가는 임시 저장소.

작업마다 별도 파일(work/<job_id>.db)을 만들고, 산출물을 내보낸 뒤 삭제한다.
영구 DB(app.db)에는 개인정보를 넣지 않는다. 처리 기록은 보관해야 하지만
개인정보는 목적 달성 후 파기해야 하므로 둘을 같은 파일에 두면 분리할 수 없다.

마스킹된 텍스트는 저장하지 않는다. 원본 + span 만 두고 필요할 때 만든다.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from ..core.verify import ID_SCORE_MIN, needs_priority_review
from ..engines.base import Span
from . import migrations

log = logging.getLogger(__name__)

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS col_profile (
    file_idx       INTEGER NOT NULL,
    sheet          TEXT    NOT NULL,
    col_key        TEXT    NOT NULL,
    col_index      INTEGER NOT NULL,
    header_guess   TEXT,
    avg_len        REAL,
    distinct_ratio REAL,
    numeric_ratio  REAL,
    verdict        TEXT    NOT NULL,
    reason         TEXT,
    structured_pii TEXT,
    PRIMARY KEY (file_idx, sheet, col_key)
);

CREATE TABLE IF NOT EXISTS cell (
    id        INTEGER PRIMARY KEY,
    file_idx  INTEGER NOT NULL,
    sheet     TEXT    NOT NULL,
    row_no    INTEGER NOT NULL,
    col_index INTEGER NOT NULL,
    col_key   TEXT    NOT NULL,
    text      TEXT    NOT NULL,
    processed INTEGER NOT NULL DEFAULT 0,
    detection_status TEXT NOT NULL DEFAULT 'unknown'
);
CREATE INDEX IF NOT EXISTS ix_cell_todo ON cell (processed);
CREATE INDEX IF NOT EXISTS ix_cell_loc  ON cell (file_idx, sheet, row_no);

CREATE TABLE IF NOT EXISTS span (
    id      INTEGER PRIMARY KEY,
    cell_id INTEGER NOT NULL REFERENCES cell(id),
    start   INTEGER NOT NULL,
    end     INTEGER NOT NULL,
    type    TEXT    NOT NULL,
    score   REAL    NOT NULL DEFAULT 1.0,
    origin  TEXT    NOT NULL DEFAULT 'model',   -- model | user
    state   TEXT    NOT NULL DEFAULT 'active'   -- active | released
);
CREATE INDEX IF NOT EXISTS ix_span_cell ON span (cell_id, state);

CREATE TABLE IF NOT EXISTS review (
    cell_id      INTEGER PRIMARY KEY REFERENCES cell(id),
    reason       TEXT,
    damage_ratio REAL,
    must_review  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS edit (
    id      INTEGER PRIMARY KEY,
    at      TEXT NOT NULL,
    cell_id INTEGER NOT NULL,
    span_id INTEGER,
    action  TEXT NOT NULL                          -- add | release | restore
);

CREATE TABLE IF NOT EXISTS review_ack (
    cell_id INTEGER PRIMARY KEY REFERENCES cell(id),
    revision INTEGER NOT NULL,
    at TEXT NOT NULL
);
""" + f"""
-- 검수 플래그(작업 DB v3). review.flags JSON 대신 칸·순서별 한 행
{migrations.REVIEW_FLAG_DDL};
{migrations.REVIEW_FLAG_INDEX};
"""

#: 검수 목록에서 맨 앞에 두는(우선 확인) 플래그. 예전 r.flags LIKE '%…%' 조건과 같은 집합이다
PRIORITY_FLAGS = ("residual", "split_digits", "excluded_pii", "full_mask_missing", "kept_detection")
_PRIORITY_EXISTS = (
    "EXISTS (SELECT 1 FROM review_flag f WHERE f.cell_id = c.id AND f.flag IN ("
    + ",".join(f"'{f}'" for f in PRIORITY_FLAGS) + "))"
)


@dataclass
class CellRow:
    id: int
    file_idx: int
    sheet: str
    row_no: int
    col_index: int
    col_key: str
    text: str


class WorkDB:
    """작업 하나에 대응하는 SQLite 파일."""

    def __init__(self, path: Path) -> None:
        """새 작업을 처리할 때 쓴다. 파일이 없으면 만든다."""
        path.parent.mkdir(parents=True, exist_ok=True)
        self._setup(path, sqlite3.connect(path, check_same_thread=False))

    @classmethod
    def open_existing(cls, path: Path) -> "WorkDB | None":
        """이미 있는 작업 DB 만 연다(mode=rw). 파일이 없거나 빈 파일이면 None.

        검수·복원 경로는 이것만 쓴다. 확인과 열기 사이에 파일이 지워져도
        빈 DB 를 새로 만들지 않는다. 새 버전이 만든 DB 면 FutureSchemaError.
        """
        uri = Path(path).resolve().as_uri() + "?mode=rw"
        try:
            conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
        except sqlite3.OperationalError:
            return None
        try:
            if not migrations.has_tables(conn):
                conn.close()
                return None
            self = cls.__new__(cls)
            self._setup(Path(path), conn)
        except BaseException:
            conn.close()
            raise
        return self

    def _setup(self, path: Path, conn: sqlite3.Connection) -> None:
        self.path = path
        self.conn = conn
        self.conn.row_factory = sqlite3.Row
        try:
            migrations.prepare_work_db(self.conn, SCHEMA)
            self.conn.commit()
        except BaseException:
            self.conn.close()
            raise

    # -- 메타 ---------------------------------------------------------- #

    def set_meta(self, key: str, value: object) -> None:
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value, ensure_ascii=False)),
        )
        self.conn.commit()

    def get_meta(self, key: str, default=None):
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    # -- 열 프로파일 --------------------------------------------------- #

    def save_profiles(self, file_idx: int, sheet: str, profiles: list) -> None:
        self.conn.executemany(
            "INSERT OR REPLACE INTO col_profile "
            "(file_idx, sheet, col_key, col_index, header_guess, avg_len, "
            " distinct_ratio, numeric_ratio, verdict, reason, structured_pii) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    file_idx, sheet, p.col_key, p.col_index, p.header_guess,
                    p.avg_len, p.distinct_ratio, p.numeric_ratio,
                    p.verdict, p.reason, p.structured_pii,
                )
                for p in profiles
            ],
        )
        self.conn.commit()

    def structured_pii_columns(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM col_profile WHERE structured_pii IS NOT NULL"
        ).fetchall()

    def profiles(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM col_profile ORDER BY file_idx, sheet, col_index"
        ).fetchall()

    # -- 셀 ------------------------------------------------------------ #

    def add_cells(self, file_idx: int, cells: list) -> int:
        self.conn.executemany(
            "INSERT INTO cell (file_idx, sheet, row_no, col_index, col_key, text) "
            "VALUES (?,?,?,?,?,?)",
            [(file_idx, c.sheet, c.row, c.col_index, c.col_key, c.text) for c in cells],
        )
        self.conn.commit()
        return len(cells)

    def pending_cells(self, limit: int) -> list[CellRow]:
        rows = self.conn.execute(
            "SELECT id, file_idx, sheet, row_no, col_index, col_key, text "
            "FROM cell WHERE processed = 0 ORDER BY id LIMIT ?",
            (limit,),
        ).fetchall()
        return [CellRow(**dict(r)) for r in rows]

    def count_cells(self) -> tuple[int, int]:
        row = self.conn.execute(
            "SELECT COUNT(*) AS total, "
            "COALESCE(SUM(processed), 0) AS done FROM cell"
        ).fetchone()
        return int(row["total"]), int(row["done"])

    # -- 결과 저장 ----------------------------------------------------- #

    def save_result(
        self,
        cell_id: int,
        spans: list[Span],
        *,
        flags: list[str],
        reason: str,
        damage_ratio: float,
    ) -> None:
        if spans:
            self.conn.executemany(
                "INSERT INTO span (cell_id, start, end, type, score) VALUES (?,?,?,?,?)",
                [(cell_id, s.start, s.end, s.type, s.score) for s in spans],
            )
        must_review = needs_priority_review(flags, spans)
        self.conn.execute(
            "INSERT OR REPLACE INTO review "
            "(cell_id, reason, damage_ratio, must_review) VALUES (?, ?, ?, ?)",
            (cell_id, reason, damage_ratio, int(must_review)),
        )
        self._set_flags(cell_id, flags)
        self.conn.execute("UPDATE cell SET processed = 1 WHERE id = ?", (cell_id,))

    def _set_flags(self, cell_id: int, flags: list[str]) -> None:
        self.conn.execute("DELETE FROM review_flag WHERE cell_id = ?", (cell_id,))
        if flags:
            self.conn.executemany(
                "INSERT INTO review_flag (cell_id, ord, flag) VALUES (?, ?, ?)",
                [(cell_id, i, str(f)) for i, f in enumerate(flags)],
            )

    def _flags_for(self, cell_ids: list[int]) -> dict[int, list[str]]:
        """칸별 플래그 목록(저장한 순서)."""
        out: dict[int, list[str]] = {}
        ids = list(cell_ids)
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            marks = ",".join("?" * len(chunk))
            for r in self.conn.execute(
                f"SELECT cell_id, flag FROM review_flag WHERE cell_id IN ({marks}) ORDER BY cell_id, ord",
                chunk,
            ):
                out.setdefault(int(r["cell_id"]), []).append(r["flag"])
        return out

    def commit(self) -> None:
        self.conn.commit()

    # -- 조회 ---------------------------------------------------------- #

    def active_spans(self, cell_id: int) -> list[Span]:
        rows = self.conn.execute(
            "SELECT start, end, type, score FROM span "
            "WHERE cell_id = ? AND state = 'active' ORDER BY start",
            (cell_id,),
        ).fetchall()
        return [Span(r["start"], r["end"], r["type"], r["score"]) for r in rows]

    def all_cells(self) -> list[CellRow]:
        rows = self.conn.execute(
            "SELECT id, file_idx, sheet, row_no, col_index, col_key, text "
            "FROM cell ORDER BY id"
        ).fetchall()
        return [CellRow(**dict(r)) for r in rows]

    def iter_cells(self, chunk: int = 2000):
        """셀을 조금씩 꺼낸다. 1만 행이면 2만 칸이라 한꺼번에 들면 메모리를 먹는다."""
        last = 0
        while True:
            rows = self.conn.execute(
                "SELECT id, file_idx, sheet, row_no, col_index, col_key, text "
                "FROM cell WHERE id > ? ORDER BY id LIMIT ?",
                (last, chunk),
            ).fetchall()
            if not rows:
                return
            for r in rows:
                yield CellRow(**dict(r))
            last = rows[-1]["id"]

    def pending_count(self) -> int:
        row = self.conn.execute("SELECT COUNT(*) AS n FROM cell WHERE processed = 0").fetchone()
        return int(row["n"])

    def clear_results(self, cell_ids: list[int]) -> None:
        """재처리 전에 그 셀의 기존 결과를 지운다. 중복 span 이 생기지 않게."""
        if not cell_ids:
            return
        marks = ",".join("?" * len(cell_ids))
        self.conn.execute(f"DELETE FROM span WHERE cell_id IN ({marks})", cell_ids)
        self.conn.execute(f"DELETE FROM review WHERE cell_id IN ({marks})", cell_ids)
        self.conn.execute(f"DELETE FROM review_flag WHERE cell_id IN ({marks})", cell_ids)
        self.conn.commit()

    def type_counts(self) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT type, COUNT(*) AS n FROM span WHERE state = 'active' GROUP BY type"
        ).fetchall()
        return {r["type"]: int(r["n"]) for r in rows}

    def list_review_rows(
        self, *, file_idx: int | None = None, sheet: str | None = None,
        columns: list[str] | None = None, must_review: bool = False,
        limit: int = 100, offset: int = 0,
    ) -> list[dict]:
        """검수 대상 열을 같은 파일·시트·행 단위로 묶어 반환한다."""
        where = ["1=1"]
        args: list[object] = []
        if file_idx is not None:
            where.append("c.file_idx = ?")
            args.append(file_idx)
        if sheet:
            where.append("c.sheet = ?")
            args.append(sheet)
        if columns:
            marks = ",".join("?" for _ in columns)
            where.append(f"c.col_key IN ({marks})")
            args.extend(columns)
        if must_review:
            where.append("r.must_review = 1")

        condition = " AND ".join(where)
        key_rows = self.conn.execute(
            "SELECT c.file_idx, c.sheet, c.row_no "
            "FROM cell c JOIN review r ON r.cell_id = c.id "
            f"WHERE {condition} "
            "GROUP BY c.file_idx, c.sheet, c.row_no "
            f"ORDER BY MAX(CASE WHEN {_PRIORITY_EXISTS} THEN 2 WHEN r.must_review=1 THEN 1 ELSE 0 END) DESC, c.file_idx, c.sheet, c.row_no LIMIT ? OFFSET ?",
            (*args, limit, offset),
        ).fetchall()
        if not key_rows:
            return []

        row_condition = " OR ".join(
            "(c.file_idx = ? AND c.sheet = ? AND c.row_no = ?)"
            for _ in key_rows
        )
        row_args: list[object] = []
        for row in key_rows:
            row_args.extend((row["file_idx"], row["sheet"], row["row_no"]))
        cell_where = [f"({row_condition})"]
        if columns:
            marks = ",".join("?" for _ in columns)
            cell_where.append(f"c.col_key IN ({marks})")
            row_args.extend(columns)
        if must_review:
            cell_where.append("r.must_review = 1")

        rows = self.conn.execute(
            "SELECT c.id, c.file_idx, c.sheet, c.row_no, c.col_index, c.col_key, "
            "       p.header_guess, LENGTH(c.text) AS text_len, "
            "       SUBSTR(c.text, 1, 240) AS text_preview, r.reason, "
            "       r.damage_ratio, r.must_review, "
            "       (SELECT COUNT(*) FROM span s WHERE s.cell_id = c.id AND s.state='active') AS spans, "
            "       (SELECT COUNT(*) FROM edit e WHERE e.cell_id = c.id) AS edits "
            "FROM cell c JOIN review r ON r.cell_id = c.id "
            "LEFT JOIN col_profile p ON p.file_idx = c.file_idx "
            " AND p.sheet = c.sheet AND p.col_key = c.col_key "
            f"WHERE {' AND '.join(cell_where)} "
            "ORDER BY c.file_idx, c.sheet, c.row_no, c.col_index",
            row_args,
        ).fetchall()

        flags_by_cell = self._flags_for([int(row["id"]) for row in rows])
        grouped: dict[tuple[int, str, int], dict] = {}
        for row in rows:
            key = (int(row["file_idx"]), row["sheet"], int(row["row_no"]))
            item = grouped.setdefault(
                key,
                {"file_idx": key[0], "sheet": key[1], "row_no": key[2], "cells": []},
            )
            flags = flags_by_cell.get(int(row["id"]), [])
            item["cells"].append({
                "id": int(row["id"]),
                "col_index": int(row["col_index"]),
                "col_key": row["col_key"],
                "header_guess": row["header_guess"] or "",
                "text_len": int(row["text_len"] or 0),
                "text_preview": row["text_preview"] or "",
                "spans": int(row["spans"] or 0),
                "reason": row["reason"] or "",
                "flags": flags,
                "must_review": bool(row["must_review"]),
                "damage_ratio": row["damage_ratio"],
                "edits": int(row["edits"] or 0),
            })
        return list(grouped.values())

    # -- 종료 ---------------------------------------------------------- #

    # -- 검수 (M3) ----------------------------------------------------- #

    def review_file_counts(self) -> list[dict]:
        """파일별 건수. 파일 여러 개를 한 목록에서 다룰 때 필요하다."""
        rows = self.conn.execute(
            "SELECT c.file_idx, COUNT(*) AS total, "
            "       SUM(CASE WHEN r.must_review = 1 THEN 1 ELSE 0 END) AS must_review "
            "FROM cell c JOIN review r ON r.cell_id = c.id "
            "GROUP BY c.file_idx ORDER BY c.file_idx"
        ).fetchall()
        return [
            {"file_idx": int(r["file_idx"]), "total": int(r["total"]),
             "must_review": int(r["must_review"] or 0)}
            for r in rows
        ]

    def review_layout(self) -> list[dict]:
        """검수 화면에 필요한 파일·시트·열 구조를 반환한다."""
        rows = self.conn.execute(
            "SELECT c.file_idx, c.sheet, c.col_key, c.col_index, "
            "       p.header_guess, COUNT(DISTINCT c.row_no) AS rows, "
            "       SUM(CASE WHEN r.must_review = 1 THEN 1 ELSE 0 END) AS must_review "
            "FROM cell c JOIN review r ON r.cell_id = c.id "
            "LEFT JOIN col_profile p ON p.file_idx = c.file_idx "
            " AND p.sheet = c.sheet AND p.col_key = c.col_key "
            "GROUP BY c.file_idx, c.sheet, c.col_key, c.col_index, p.header_guess "
            "ORDER BY c.file_idx, c.sheet, c.col_index"
        ).fetchall()
        files: dict[int, dict] = {}
        for row in rows:
            file = files.setdefault(
                int(row["file_idx"]), {"file_idx": int(row["file_idx"]), "sheets": {}}
            )
            sheets = file["sheets"]
            sheet = sheets.setdefault(row["sheet"], {"sheet": row["sheet"], "columns": []})
            sheet["columns"].append({
                "col_key": row["col_key"],
                "col_index": int(row["col_index"]),
                "header_guess": row["header_guess"] or "",
                "rows": int(row["rows"] or 0),
                "must_review": int(row["must_review"] or 0),
            })
        return [
            {**file, "sheets": list(file["sheets"].values())}
            for file in files.values()
        ]

    def review_summary(self) -> dict:
        """필터 탭에 쓸 건수. 사유별로 센다."""
        total = self.conn.execute("SELECT COUNT(*) AS n FROM review").fetchone()["n"]
        must_review = self.conn.execute(
            "SELECT COUNT(*) AS n FROM review WHERE must_review = 1"
        ).fetchone()["n"]
        edited = self.conn.execute(
            "SELECT COUNT(DISTINCT cell_id) AS n FROM edit"
        ).fetchone()["n"]

        return {
            "total": int(total), "must_review": int(must_review),
            "edited": int(edited),
        }

    def cell_detail(self, cell_id: int) -> dict | None:
        """검수 화면용. 원문과 span 을 함께 돌려준다 (이 컴퓨터 안에서만 쓰인다)."""
        row = self.conn.execute(
            "SELECT c.id, c.file_idx, c.sheet, c.row_no, c.col_index, c.col_key, c.text, "
            "       r.reason, r.damage_ratio, c.detection_status "
            "FROM cell c LEFT JOIN review r ON r.cell_id = c.id WHERE c.id = ?",
            (cell_id,),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["flags"] = self._flags_for([cell_id]).get(cell_id, [])
        d["spans"] = [
            dict(s) for s in self.conn.execute(
                "SELECT id, start, end, type, score, origin, state FROM span "
                "WHERE cell_id = ? ORDER BY start", (cell_id,)
            ).fetchall()
        ]
        d["edits"] = [
            dict(e) for e in self.conn.execute(
                "SELECT id, at, span_id, action FROM edit WHERE cell_id = ? ORDER BY id",
                (cell_id,),
            ).fetchall()
        ]
        return d

    def neighbor_cells(self, cell_id: int, *, file_idx: int | None = None) -> dict:
        """같은 파일 안에서 이전·다음 셀 id."""
        where = ["1=1"]
        args: list = []
        if file_idx is not None:
            where.append("c.file_idx = ?")
            args.append(file_idx)
        cond = " AND ".join(where)
        prev = self.conn.execute(
            f"SELECT c.id FROM cell c JOIN review r ON r.cell_id=c.id "
            f"WHERE {cond} AND c.id < ? ORDER BY c.id DESC LIMIT 1", (*args, cell_id)
        ).fetchone()
        nxt = self.conn.execute(
            f"SELECT c.id FROM cell c JOIN review r ON r.cell_id=c.id "
            f"WHERE {cond} AND c.id > ? ORDER BY c.id ASC LIMIT 1", (*args, cell_id)
        ).fetchone()
        return {"prev": prev["id"] if prev else None, "next": nxt["id"] if nxt else None}

    def add_user_span(self, cell_id: int, start: int, end: int, typ: str) -> int:
        """사람이 찾아낸 개인정보를 추가한다. 모델이 놓친 것이다."""
        cur = self.conn.execute(
            "INSERT INTO span (cell_id, start, end, type, score, origin, state) "
            "VALUES (?,?,?,?,1.0,'user','active')",
            (cell_id, start, end, typ),
        )
        span_id = int(cur.lastrowid)
        self._log(cell_id, span_id, "add")
        self.conn.commit()
        return span_id

    def set_span_state(self, span_id: int, state: str) -> dict | None:
        """해제·복원. 행을 지우지 않고 state 만 바꾼다.

        지워버리면 '모델이 잘못 찾은 것' 기록이 사라져 다음 학습에 쓸 수 없다.
        """
        row = self.conn.execute("SELECT cell_id, origin FROM span WHERE id = ?", (span_id,)).fetchone()
        if not row:
            return None
        self.conn.execute("UPDATE span SET state = ? WHERE id = ?", (state, span_id))
        self._log(row["cell_id"], span_id, "release" if state == "released" else "restore")
        self.conn.commit()
        return {"cell_id": row["cell_id"], "origin": row["origin"], "state": state}

    def set_span_type(self, span_id: int, typ: str) -> int | None:
        row = self.conn.execute("SELECT cell_id FROM span WHERE id = ?", (span_id,)).fetchone()
        if not row:
            return None
        self.conn.execute("UPDATE span SET type = ? WHERE id = ?", (typ, span_id))
        self._log(row["cell_id"], span_id, "retype")
        self.conn.commit()
        return int(row["cell_id"])

    def edit_count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) AS n FROM edit").fetchone()["n"])

    def acknowledge(self, cell_id: int, revision: int) -> None:
        from datetime import datetime
        if not self.cell_detail(cell_id):
            raise LookupError('해당 검토 항목이 없습니다.')
        self.conn.execute('INSERT OR REPLACE INTO review_ack(cell_id, revision, at) VALUES(?,?,?)',
                          (cell_id, revision, datetime.now().isoformat()))
        self.conn.commit()

    def acknowledged(self, cell_id: int) -> bool:
        row = self.conn.execute('SELECT revision FROM review_ack WHERE cell_id=?', (cell_id,)).fetchone()
        return bool(row and row['revision'] == self.edit_count())

    def update_review(self, cell_id, flags, reason, damage_ratio, required=False):
        cur = self.conn.execute('UPDATE review SET reason=?, damage_ratio=?, must_review=? WHERE cell_id=?',
                                (reason, damage_ratio, int(required), cell_id))
        if cur.rowcount:  # 검수 행이 있는 칸만(예전과 같이 없는 행은 만들지 않는다)
            self._set_flags(cell_id, flags)

    def priority_file_counts(self) -> dict[int, int]:
        """파일별 우선 확인 플래그가 있는 칸 수."""
        return {
            int(r["file_idx"]): int(r["n"]) for r in self.conn.execute(
                "SELECT c.file_idx, COUNT(*) AS n FROM cell c JOIN review r ON r.cell_id=c.id "
                f"WHERE {_PRIORITY_EXISTS} GROUP BY c.file_idx"
            )
        }

    def edit_log(self, limit: int = 2000) -> list[dict]:
        rows = self.conn.execute(
            "SELECT e.id, e.at, e.action, e.cell_id, e.span_id, "
            "       c.file_idx, c.sheet, c.row_no, c.col_key, s.type, s.origin "
            "FROM edit e JOIN cell c ON c.id = e.cell_id "
            "LEFT JOIN span s ON s.id = e.span_id ORDER BY e.id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def _log(self, cell_id: int, span_id: int | None, action: str) -> None:
        from datetime import datetime

        self.conn.execute(
            "INSERT INTO edit (at, cell_id, span_id, action) VALUES (?,?,?,?)",
            (datetime.now().isoformat(timespec="seconds"), cell_id, span_id, action),
        )

    # -- 종료 ---------------------------------------------------------- #

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:  # pragma: no cover
            pass

    def purge(self) -> None:
        """개인정보가 담긴 파일을 지운다. WAL 파일까지 같이 지운다."""
        self.close()
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.path) + suffix)
            if p.exists():
                try:
                    p.unlink()
                except OSError as exc:  # pragma: no cover
                    log.warning("작업 DB 삭제 실패: %s (%s)", p, exc)
