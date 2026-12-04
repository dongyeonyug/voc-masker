"""S5 테스트용: 작업 DB v2(review.flags JSON 열) 를 만든다. 300행, 합성 데이터.

V2_SCHEMA 는 작업 DB v2 시점의 work_db.SCHEMA 를 그대로 얼린 것이다(이후 SCHEMA 가 바뀌어도 고정).
"""
from __future__ import annotations

import json
import random
import sqlite3
from pathlib import Path

V2_SCHEMA = """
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
    flags        TEXT,                             -- JSON 배열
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
"""

#: 작업 DB 에 실제로 저장되는 플래그 이름 전부
FLAGS = (
    "residual", "no_detection", "over_masked", "low_score", "split_digits",
    "full_mask_missing", "excluded_pii", "kept_detection", "kept_soft_detection",
)
ROWS = 300


def make_v2_work_db(path: Path, *, seed: int = 20261202, rows: int = ROWS) -> Path:
    """파일 2개 × 시트 2개에 걸친 rows 행 × 열 2개(B, C). 일부 칸은 검수 행이 없다(INNER JOIN 확인용)."""
    rnd = random.Random(seed)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.executescript(V2_SCHEMA)
        conn.execute("PRAGMA user_version = 2")
        conn.execute("INSERT INTO meta (key, value) VALUES ('engine', ?)",
                     (json.dumps({"name": "regex-dummy", "version": "0", "types": [], "spec": "1.0"}),))
        for file_idx in (0, 1):
            for sheet in ("접수", "추가"):
                for col_index, col_key in ((2, "B"), (3, "C")):
                    conn.execute(
                        "INSERT INTO col_profile (file_idx, sheet, col_key, col_index, header_guess, verdict)"
                        " VALUES (?, ?, ?, ?, ?, 'freetext')",
                        (file_idx, sheet, col_key, col_index, f"머리글{col_key}"),
                    )
        cell_id = 0
        for i in range(rows):
            file_idx, sheet, row_no = i % 2, ("접수" if i % 3 else "추가"), i + 2
            for col_index, col_key in ((2, "B"), (3, "C")):
                cell_id += 1
                text = f"합성 {i}행 {col_key}열 문의 내용입니다"
                conn.execute(
                    "INSERT INTO cell (id, file_idx, sheet, row_no, col_index, col_key, text, processed,"
                    " detection_status) VALUES (?, ?, ?, ?, ?, ?, ?, 1, 'detected')",
                    (cell_id, file_idx, sheet, row_no, col_index, col_key, text),
                )
                if rnd.random() < 0.3:
                    conn.execute("INSERT INTO span (cell_id, start, end, type, score) VALUES (?, 0, 2, 'name', ?)",
                                 (cell_id, round(rnd.random(), 3)))
                if rnd.random() < 0.08:
                    continue  # 검수 행 없음
                k = rnd.choice((0, 0, 0, 1, 1, 2, 3))
                flags = rnd.sample(FLAGS, k)  # 무작위 순서 — 순서 보존을 확인한다
                conn.execute(
                    "INSERT INTO review (cell_id, reason, flags, damage_ratio, must_review) VALUES (?, ?, ?, ?, ?)",
                    (cell_id, f"사유{k}" if k else "", json.dumps(flags, ensure_ascii=False),
                     round(rnd.random(), 4), int(rnd.random() < 0.2)),
                )
                if rnd.random() < 0.05:
                    conn.execute("INSERT INTO edit (at, cell_id, span_id, action) VALUES ('2026-12-01T00:00:00', ?, NULL, 'add')",
                                 (cell_id,))
        conn.commit()
    finally:
        conn.close()
    return path
