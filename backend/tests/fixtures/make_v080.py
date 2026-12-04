"""0.8.0 이 만들던 app.db / 작업 DB 를 재현하는 빌더.

0.8.0 은 user_version 을 쓰지 않았으므로(0) 마이그레이션 입력으로 쓴다.
app.db DDL 은 0.8.0 모델의 create_all 결과이고, 작업 DB 는 현재 SCHEMA 에
0.8.0 `_migrate` 가 붙이던 detection_status 열을 더한 것이다.
원래 파일명이 든 행을 일부러 넣는다(데이터 보존 확인용).
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from app.store.work_db import SCHEMA

APP_DDL_080 = """
CREATE TABLE audit (
    id INTEGER NOT NULL, at DATETIME NOT NULL, job_id VARCHAR(32),
    action VARCHAR(32) NOT NULL, detail TEXT NOT NULL, PRIMARY KEY (id)
);
CREATE INDEX ix_audit_at ON audit (at);
CREATE INDEX ix_audit_job_id ON audit (job_id);
CREATE TABLE engine (
    id INTEGER NOT NULL, name VARCHAR(128) NOT NULL, version VARCHAR(32) NOT NULL,
    adapter VARCHAR(32) NOT NULL, path TEXT NOT NULL, types_json TEXT NOT NULL,
    registered_at DATETIME NOT NULL, available BOOLEAN NOT NULL, error TEXT,
    eval_recall FLOAT, eval_precision FLOAT, eval_ms_per_cell FLOAT, eval_at DATETIME,
    PRIMARY KEY (id)
);
CREATE UNIQUE INDEX ix_engine_name ON engine (name);
CREATE TABLE job (
    id VARCHAR(32) NOT NULL, created_at DATETIME NOT NULL, finished_at DATETIME,
    status VARCHAR(16) NOT NULL, engine_name VARCHAR(128) NOT NULL,
    engine_version VARCHAR(32) NOT NULL, app_version VARCHAR(32) NOT NULL,
    mask_style VARCHAR(16) NOT NULL, file_count INTEGER NOT NULL,
    skipped_count INTEGER NOT NULL, row_count INTEGER NOT NULL, cell_count INTEGER NOT NULL,
    span_count INTEGER NOT NULL, edit_count INTEGER NOT NULL, flagged_count INTEGER NOT NULL,
    elapsed_ms INTEGER NOT NULL, purged_at DATETIME, error TEXT, PRIMARY KEY (id)
);
CREATE INDEX ix_job_status ON job (status);
CREATE TABLE settings ("key" VARCHAR(64) NOT NULL, value TEXT NOT NULL, PRIMARY KEY ("key"));
CREATE TABLE job_file (
    id INTEGER NOT NULL, job_id VARCHAR(32) NOT NULL, idx INTEGER NOT NULL,
    filename TEXT NOT NULL, sheet TEXT NOT NULL, rows INTEGER NOT NULL,
    status VARCHAR(16) NOT NULL, error TEXT, out_name TEXT,
    PRIMARY KEY (id), FOREIGN KEY(job_id) REFERENCES job (id)
);
CREATE INDEX ix_job_file_job_id ON job_file (job_id);
CREATE TABLE job_stat (
    id INTEGER NOT NULL, job_id VARCHAR(32) NOT NULL, type VARCHAR(32) NOT NULL,
    count INTEGER NOT NULL, PRIMARY KEY (id), FOREIGN KEY(job_id) REFERENCES job (id)
);
CREATE INDEX ix_job_stat_job_id ON job_stat (job_id);
"""

DONE_JOB = "20261101_090000_ab12"
PURGED_JOB = "20261001_090000_cd34"
ORIGINAL_NAME = "고객의소리_2026년10월_홍길동.xlsx"
OUT_NAME = "1_고객의소리_2026년10월_홍길동_마스킹_r1.xlsx"


def make_app_db(path: Path) -> Path:
    """0.8.0 app.db. 완료 작업 1개(원래 파일명 포함)와 파기된 작업 1개."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.executescript(APP_DDL_080)
        job_cols = (
            "id, created_at, finished_at, status, engine_name, engine_version, app_version,"
            " mask_style, file_count, skipped_count, row_count, cell_count, span_count,"
            " edit_count, flagged_count, elapsed_ms, purged_at, error"
        )
        conn.execute(
            f"INSERT INTO job ({job_cols}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (DONE_JOB, "2026-11-01 00:00:00.000000", "2026-11-01 00:05:00.000000", "done",
             "dummy", "0.1", "0.8.0", "token", 1, 0, 10, 20, 7, 0, 1, 300000, None,
             f"저장 실패: {ORIGINAL_NAME}"),
        )
        conn.execute(
            f"INSERT INTO job ({job_cols}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (PURGED_JOB, "2026-10-01 00:00:00.000000", "2026-10-01 00:02:00.000000", "done",
             "dummy", "0.1", "0.8.0", "token", 1, 0, 5, 5, 2, 0, 0, 120000,
             "2026-10-08 00:00:00.000000", None),
        )
        conn.execute(
            "INSERT INTO job_file (job_id, idx, filename, sheet, rows, status, error, out_name)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (DONE_JOB, 0, ORIGINAL_NAME, "Sheet1", 10, "done", None, OUT_NAME),
        )
        conn.execute("INSERT INTO job_stat (job_id, type, count) VALUES (?,?,?)",
                     (DONE_JOB, "name", 4))
        conn.execute(
            "INSERT INTO audit (at, job_id, action, detail) VALUES (?,?,?,?)",
            ("2026-11-01 00:05:00.000000", DONE_JOB, "finish", "ok"),
        )
        conn.execute("INSERT INTO settings (key, value) VALUES ('retention_days', '7')")
        conn.commit()
    finally:
        conn.close()
    return path


def make_work_db(path: Path) -> Path:
    """0.8.0 작업 DB. user_version 0, 원문 셀 하나와 검수 행 하나."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        # 0.8.0 SCHEMA 의 cell 에는 detection_status 가 없고 _migrate 가 ALTER 로 붙였다.
        conn.executescript(SCHEMA.replace(",\n    detection_status TEXT NOT NULL DEFAULT 'unknown'", ""))
        conn.execute("ALTER TABLE cell ADD COLUMN detection_status TEXT NOT NULL DEFAULT 'unknown'")
        # 0.8.0 에는 review_flag 가 없고 review.flags(JSON) 열이 있었다(작업 DB v3 에서 정규화)
        conn.execute("DROP TABLE IF EXISTS review_flag")
        conn.execute("ALTER TABLE review ADD COLUMN flags TEXT")
        conn.execute(
            "INSERT INTO cell (id, file_idx, sheet, row_no, col_index, col_key, text, processed)"
            " VALUES (1, 0, 'Sheet1', 2, 1, 'B', '홍길동 010-1234-5678', 1)"
        )
        conn.execute("INSERT INTO review (cell_id, reason, flags, must_review) VALUES (1, 'x', '[]', 1)")
        conn.execute("INSERT INTO meta (key, value) VALUES ('engine', '\"dummy\"')")
        conn.commit()
    finally:
        conn.close()
    return path
