"""작업 실행기 — 백그라운드 스레드로 돌고 진행률을 보고한다.

지켜야 할 것
 - 파일 하나가 깨져도 나머지는 계속 처리한다 (실패 격리)
 - 중단 후 다시 시작하면 처리 안 된 셀만 한다 (cell.processed)
 - UI 요청이 처리를 막지 않는다 (쓰기는 이 스레드만)
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from functools import wraps
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .. import config
from ..core import combine, excel_io, grouping, masking, verify
from ..engines import regex_only
from ..engines.base import MaskingEngine, Span, sanitize
from .. import logging_setup
from . import errors, retention, safety
from .ids import is_job_id, validate_job_id
from ..store import models
from ..store.migrations import SchemaError
from ..store.work_db import WorkDB

log = logging.getLogger(__name__)

#: 프로그램이 처리 도중 종료되어 중단된 작업의 오류 코드
E_INTERRUPTED = errors.E_INTERRUPTED
#: app.db 진행 상태를 묶어 기록하는 최소 간격(초)
PERSIST_INTERVAL = 2.0
CHECKPOINT_VERSION = 1


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _from_iso(value) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def lock_job(fn):
    @wraps(fn)
    def call(self, job_id, *args, **kwargs):
        state = self.get(job_id)
        if not state: return fn(self, job_id, *args, **kwargs)
        with state.workflow_lock: return fn(self, job_id, *args, **kwargs)
    return call

def lock_state(fn):
    @wraps(fn)
    def call(self, state, *args, **kwargs):
        with state.workflow_lock: return fn(self, state, *args, **kwargs)
    return call


@dataclass
class FileSlot:
    idx: int
    path: Path
    name: str
    sheets: list[str] | None = None
    status: str = "pending"      # pending | running | done | skipped
    #: 화면 문구(메모리·작업 DB 전용). app.db 에는 error_code 만 남긴다
    error: str | None = None
    error_code: str | None = None
    rows: int = 0
    out_path: Path | None = None
    plan: excel_io.WorkbookPlan | None = None
    #: 체크포인트의 시트별 머리글 행. 복원 때 원본이 바뀌었는지 확인한다
    header_rows: dict[str, int | None] | None = None

    def current_header_rows(self) -> dict[str, int | None] | None:
        if self.plan and self.plan.ok:
            return {sp.sheet: sp.header_row for sp in self.plan.sheets}
        return self.header_rows


@dataclass
class JobState:
    id: str
    status: str = "queued"
    files: list[FileSlot] = field(default_factory=list)
    #: (file_idx, 시트, 열문자) → 'freetext' | 'skip'  — 사람이 바꾼 판정
    overrides: dict[tuple[int, str, str], str] = field(default_factory=dict)
    column_actions: dict | None = None
    workflow_lock: object = field(default_factory=threading.RLock, repr=False)
    workflow: dict = field(default_factory=dict)
    phase: str = 'queued'
    #: 양식 그룹 (머리글이 같은 파일 묶음). 같은 양식은 반드시 같게 처리된다
    groups: list = field(default_factory=list)
    total_cells: int = 0
    done_cells: int = 0
    span_count: int = 0
    total_chars: int = 0
    masked_chars: int = 0
    review_items: list[dict] = field(default_factory=list)
    started_at: float = 0.0
    finished_at: float = 0.0
    started_dt: datetime = field(default_factory=lambda: datetime.now())
    finished_dt: datetime | None = None
    current: str = ""
    message: str = ""
    #: 화면 문구(코드표의 사용자 문구). 예외 문자열은 넣지 않는다
    error: str | None = None
    #: app.db job.error 에 남기는 코드(jobs/errors.py)
    error_code: str | None = None
    engine_name: str = ""
    engine_version: str = ""
    mask_style: str = masking.STYLE_TOKEN
    combined_path: Path | None = None
    combined_note: str = ""
    manual_columns: int = 0
    #: 중단·실패한 작업을 이어서 할 수 있는지. 처리 안 된 칸이 남아 있으면 True
    resumable: bool = False
    resumed: int = 0
    cancel: threading.Event = field(default_factory=threading.Event)
    #: 0.8.0 작업(job_state 없음). 삭제만 가능하다
    legacy: bool = False
    #: 복원했지만 검증할 수 없는 이유 (예: '원본 변경')
    legacy_reason: str = ""
    persisted_at: float = field(default=0.0, repr=False)

    @property
    def percent(self) -> float:
        if not self.total_cells:
            return 0.0
        return min(100.0, self.done_cells / self.total_cells * 100.0)

    @property
    def elapsed(self) -> float:
        if not self.started_at:
            return 0.0
        return (self.finished_at or time.time()) - self.started_at

    @property
    def eta(self) -> float | None:
        if self.done_cells < 20 or not self.total_cells:
            return None
        rate = self.elapsed / self.done_cells
        return max(0.0, (self.total_cells - self.done_cells) * rate)

    @property
    def damage_ratio(self) -> float:
        return self.masked_chars / max(1, self.total_chars)

    def snapshot(self) -> dict:
        return {
            "id": self.id,
            "phase": self.phase,
            "workflow": self.workflow,
            "development": True,
            "column_actions": [{"file_idx": fi, "sheet": sheet, "col_key": col, **policy}
                               for (fi, sheet, col), policy in (self.column_actions or {}).items()],
            "status": self.status,
            "percent": round(self.percent, 1),
            "done_cells": self.done_cells,
            "total_cells": self.total_cells,
            "span_count": self.span_count,
            "damage_ratio": round(self.damage_ratio, 4),
            "review_count": len(self.review_items),
            "manual_columns": self.manual_columns,
            "form_groups": [
                {"gid": g.gid, "label": g.label, "files": len({m.file_idx for m in g.members}),
                 "targets": g.target_count}
                for g in self.groups
            ],
            "elapsed": round(self.elapsed, 1),
            "eta": round(self.eta, 1) if self.eta is not None else None,
            "current": self.current,
            "message": self.message,
            "error": self.error,
            "error_code": self.error_code,
            "engine": self.engine_name,
            "mask_style": self.mask_style,
            "resumable": self.resumable,
            "resumed": self.resumed,
            "has_combined": self.combined_path is not None,
            "combined_note": self.combined_note,
            "legacy": self.legacy,
            "legacy_reason": self.legacy_reason,
            "files": [
                {
                    "idx": f.idx,
                    "name": f.name,
                    "status": f.status,
                    "rows": f.rows,
                    "error": f.error,
                    "error_code": f.error_code,
                    "out": f.out_path.name if f.out_path else None,
                }
                for f in self.files
            ],
        }

    # -- 체크포인트 (작업 DB meta 'job_state') -------------------------- #

    def to_checkpoint(self, status: str | None = None) -> dict:
        """재시작 후 복원에 필요한 식별 상태. 작업 DB 안에만 저장한다(삭제 단위)."""
        status = status or self.status
        return {
            "version": CHECKPOINT_VERSION,
            "id": self.id,
            "status": status,
            "phase": status if status in ("done", "failed", "cancelled") else self.phase,
            "files": [
                {
                    "idx": f.idx, "name": f.name, "path": str(f.path), "sheets": f.sheets,
                    "status": f.status, "error": f.error, "error_code": f.error_code, "rows": f.rows,
                    "out_path": str(f.out_path) if f.out_path else None,
                    "header_rows": f.current_header_rows(),
                }
                for f in self.files
            ],
            "column_actions": None if self.column_actions is None else [
                [[fi, sheet, col], policy] for (fi, sheet, col), policy in self.column_actions.items()
            ],
            "overrides": [[[fi, sheet, col], verdict] for (fi, sheet, col), verdict in self.overrides.items()],
            "mask_style": self.mask_style,
            "combined_path": str(self.combined_path) if self.combined_path else None,
            "combined_note": self.combined_note,
            "manual_columns": self.manual_columns,
            "resumed": self.resumed,
            "engine": self.engine_name,
            "engine_version": self.engine_version,
            "total_cells": self.total_cells,
            "done_cells": self.done_cells,
            "span_count": self.span_count,
            "total_chars": self.total_chars,
            "masked_chars": self.masked_chars,
            "review_items": self.review_items,
            "error": self.error,
            "error_code": self.error_code,
            "resumable": self.resumable,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "started_dt": _iso(self.started_dt),
            "finished_dt": _iso(self.finished_dt),
        }

    @classmethod
    def from_checkpoint(cls, cp: dict) -> "JobState":
        state = cls(
            id=cp["id"],
            status=cp.get("status", "cancelled"),
            phase=cp.get("phase") or cp.get("status", "cancelled"),
            overrides={(int(k[0]), str(k[1]), str(k[2])): v for k, v in cp.get("overrides") or []},
            column_actions=None if cp.get("column_actions") is None else {
                (int(k[0]), str(k[1]), str(k[2])): dict(p) for k, p in cp["column_actions"]
            },
            mask_style=cp.get("mask_style", masking.STYLE_TOKEN),
            combined_path=Path(cp["combined_path"]) if cp.get("combined_path") else None,
            combined_note=cp.get("combined_note", ""),
            manual_columns=int(cp.get("manual_columns", 0)),
            resumed=int(cp.get("resumed", 0)),
            engine_name=cp.get("engine", ""),
            engine_version=cp.get("engine_version", ""),
            total_cells=int(cp.get("total_cells", 0)),
            done_cells=int(cp.get("done_cells", 0)),
            span_count=int(cp.get("span_count", 0)),
            total_chars=int(cp.get("total_chars", 0)),
            masked_chars=int(cp.get("masked_chars", 0)),
            review_items=list(cp.get("review_items") or []),
            error=cp.get("error"),
            error_code=cp.get("error_code"),
            resumable=bool(cp.get("resumable", False)),
            started_at=float(cp.get("started_at") or 0.0),
            finished_at=float(cp.get("finished_at") or 0.0),
            finished_dt=_from_iso(cp.get("finished_dt")),
        )
        state.started_dt = _from_iso(cp.get("started_dt")) or state.started_dt
        state.files = [
            FileSlot(
                idx=int(f["idx"]), path=Path(f["path"]), name=f["name"], sheets=f.get("sheets"),
                status=f.get("status", "pending"), error=f.get("error"),
                error_code=f.get("error_code"), rows=int(f.get("rows", 0)),
                out_path=Path(f["out_path"]) if f.get("out_path") else None,
                header_rows=f.get("header_rows"),
            )
            for f in cp.get("files") or []
        ]
        return state

    def normalize_interrupted(self) -> None:
        """처리 도중 프로그램이 꺼진 작업은 중단 상태로 본다(시작 시 정리와 같은 규칙)."""
        if self.status in ("queued", "running"):
            self.status = self.phase = "cancelled"
            self.error_code = E_INTERRUPTED
            self.error = errors.message(E_INTERRUPTED)
            self.message = "프로그램이 종료되어 중단되었습니다"
            self.resumable = self.done_cells < self.total_cells
            if not self.finished_at:
                self.finished_at = time.time()


def apply_plan_policy(state: JobState) -> int:
    """열 판정 2·3패스. _plan 과 재시작 복원이 같은 순서로 쓴다.

    같은 양식끼리 묶어 판정을 통일하고(build_groups → apply_groups),
    사람이 바꾼 판정(overrides)을 덮어쓴다. 덮어쓴 열 수를 돌려준다.
    """
    plans = {s.idx: s.plan for s in state.files if s.plan}
    names = {s.idx: s.name for s in state.files}
    state.groups = grouping.build_groups(plans, names)
    grouping.apply_groups(plans, state.groups)

    manual = 0
    for slot in state.files:
        if not slot.plan or not slot.plan.ok:
            continue
        mine = {
            (sheet, col): verdict
            for (fi, sheet, col), verdict in state.overrides.items()
            if fi == slot.idx
        }
        if mine:
            manual += excel_io.apply_overrides(slot.plan, mine)
    return manual


def normalize_interrupted_jobs(session_factory) -> int:
    """시작할 때 app.db 의 queued/running 작업을 중단 상태로 바꾼다. 작업 DB 는 열지 않는다."""
    with session_factory() as s:
        rows = s.query(models.Job).filter(models.Job.status.in_(("queued", "running"))).all()
        for job in rows:
            job.status = "cancelled"
            job.phase = "cancelled"
            job.error = E_INTERRUPTED
            job.resumable = (job.done_cells or 0) < (job.total_cells or 0)
        s.commit()
    if rows:
        log.info("중단된 작업 %d개를 정리했습니다", len(rows))
    return len(rows)


class JobRunner:
    """작업을 하나씩 처리한다. 동시에 여러 개를 돌리지 않는다."""

    def __init__(self, paths: config.Paths, session_factory, engine_getter) -> None:
        self.paths = paths
        self.session_factory = session_factory
        self.get_engine = engine_getter
        self.jobs: dict[str, JobState] = {}
        self._lock = threading.Lock()
        #: 삭제 중인 작업. 이 동안 get() 은 None(→410) 이고 복원하지 않는다
        self.purging: set[str] = set()
        #: 작업별 복원 락. plan_workbook 같은 긴 일을 _lock 밖에서 한다
        self._restore_locks: dict[str, threading.Lock] = {}
        #: 복원할 수 없었던 작업(음성 캐시). create() 와 forget() 에서 지운다
        self._missing: set[str] = set()

    # -- 등록 ---------------------------------------------------------- #

    def create(
        self,
        files: list[tuple[Path, str]],
        *,
        engine_name: str = "",
        mask_style: str = masking.STYLE_TOKEN,
        overrides: dict[tuple[int, str, str], str] | None = None,
        sheets: dict[int, list[str]] | None = None,
        column_actions: dict | None = None,
    ) -> JobState:
        job_id = datetime.now().strftime("%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:4]
        state = JobState(
            id=job_id,
            engine_name=engine_name,
            mask_style=mask_style,
            overrides=dict(overrides or {}),
            column_actions=column_actions,
        )
        sheets = sheets or {}
        state.files = [
            FileSlot(idx=i, path=p, name=n, sheets=sheets.get(i))
            for i, (p, n) in enumerate(files)
        ]
        with self._lock:
            self.jobs[job_id] = state
            self._missing.discard(job_id)

        upload_root = self.paths.uploads.resolve()
        upload_names = {
            p.name for p, _ in files if Path(p).resolve().parent == upload_root
        }
        with self.session_factory() as s:
            s.add(
                models.Job(
                    id=job_id,
                    status="queued",
                    phase="queued",
                    engine_name=engine_name,
                    app_version=config.APP_VERSION,
                    mask_style=mask_style,
                    file_count=len(files),
                    last_activity_at=_utcnow(),
                )
            )
            for name in sorted(upload_names):
                s.add(models.JobUpload(job_id=job_id, upload_name=name))
            s.add(models.Audit(job_id=job_id, action="job_created", detail=f"{len(files)}개 파일"))
            s.commit()

        thread = threading.Thread(target=self._run, args=(state,), daemon=True, name=f"job-{job_id}")
        thread.start()
        return state

    # -- 조회 · 지연 복원 ------------------------------------------------ #

    def peek(self, job_id: str) -> JobState | None:
        """메모리에 있는 작업만 돌려준다. 복원하지 않는다(삭제 경로 전용)."""
        if not is_job_id(job_id):
            return None
        with self._lock:
            return self.jobs.get(job_id)

    def forget(self, job_id: str) -> None:
        """메모리 상태와 음성 캐시를 지운다(삭제 성공 뒤)."""
        with self._lock:
            self.jobs.pop(job_id, None)
            self._missing.discard(job_id)
            self._drop_restore_lock(job_id)

    def _drop_restore_lock(self, job_id: str) -> None:
        """_lock 안에서 부른다. 복원 중(잠김)이 아닌 작업별 복원 락만 버린다."""
        lock = self._restore_locks.get(job_id)
        if lock is not None and not lock.locked():
            del self._restore_locks[job_id]

    def clear_missing(self) -> None:
        """음성 캐시를 비운다. 보관 정책이 바뀌면 만료 판정이 달라지므로 다시 판정한다.

        삭제된 작업은 _restore 가 app.db(purge_state)를 보고 다시 None 으로 판정한다.
        """
        with self._lock:
            self._missing.clear()

    def _gone(self, state: JobState) -> bool:
        """_lock 안에서 부른다. 삭제 중이거나 이미 메모리에서 빠진(삭제된) 상태인가."""
        return state.id in self.purging or self.jobs.get(state.id) is not state

    def get(self, job_id: str) -> JobState | None:
        """작업 상태. 메모리에 없으면 app.db 와 작업 DB 로 복원한다.

        삭제 중이거나 삭제 대기·삭제된 작업은 복원하지 않는다(None → 410).
        plan_workbook 같은 긴 일은 _lock 밖, 작업별 복원 락 안에서만 한다.
        """
        validate_job_id(job_id)
        with self._lock:
            if job_id in self.purging:
                return None
            state = self.jobs.get(job_id)
            if state is not None:
                return state
            if job_id in self._missing:
                return None
            restore_lock = self._restore_locks.setdefault(job_id, threading.Lock())

        with restore_lock:
            with self._lock:
                if job_id in self.purging:
                    return None
                state = self.jobs.get(job_id)
                if state is not None:
                    return state
                if job_id in self._missing:
                    return None
            try:
                state, cacheable = self._restore(job_id)
            except SchemaError as exc:
                log.warning("작업 DB 를 열 수 없습니다: %s (%s)", job_id, exc.__class__.__name__)
                return None
            with self._lock:
                if state is None:
                    if cacheable:
                        self._missing.add(job_id)
                    return None
                # 복원하는 동안 삭제가 시작됐거나 끝났으면 등록하지 않는다
                if job_id in self.purging or job_id in self._missing:
                    return None
                self.jobs[job_id] = state
                return state

    def _restore(self, job_id: str) -> tuple[JobState | None, bool]:
        """(상태, 음성 캐시 가능 여부). 삭제 상태는 app.db, 내용은 작업 DB 가 진실이다."""
        with self.session_factory() as s:
            row = s.get(models.Job, job_id)
            if row is None:
                return None, True
            info = dict(
                status=row.status, purge_state=row.purge_state or "none",
                engine_name=row.engine_name, mask_style=row.mask_style, cells=row.cell_count or 0,
                legacy=bool(row.legacy), purged=row.purged_at is not None,
                # sweep 과 같은 판정 함수를 쓴다(보관기간이 지났으면 복원하지 않는다)
                expired=retention.job_expired(
                    retention._read_policy(s), _utcnow(), job_id=job_id,
                    status=row.status, last_activity_at=row.last_activity_at,
                    first_download_at=row.first_download_at,
                ),
            )
        if info["purge_state"] != "none" or info["purged"] or info["expired"]:
            return None, True

        db = WorkDB.open_existing(self.paths.work / f"{job_id}.db")
        if db is None:
            return None, True
        try:
            cp = db.get_meta("job_state")
        finally:
            db.close()

        if not isinstance(cp, dict) or cp.get("id") != job_id:
            state = JobState(
                id=job_id, status=info["status"], phase=info["status"],
                engine_name=info["engine_name"], mask_style=info["mask_style"] or masking.STYLE_TOKEN,
                total_cells=info["cells"], done_cells=info["cells"],
                legacy=True, legacy_reason="이전 버전 작업",
            )
            state.normalize_interrupted()
            if not info["legacy"]:
                self._mark_legacy(job_id)
            return state, False

        state = JobState.from_checkpoint(cp)
        state.normalize_interrupted()
        self._replan(state)
        return state, False

    def _replan(self, state: JobState) -> None:
        """업로드 원본으로 plan 을 다시 계산하고 groups·overrides 를 다시 적용한다(F9, B4)."""
        for slot in state.files:
            if not slot.path.is_file():
                state.legacy_reason = state.legacy_reason or "원본 없음"
                continue
            slot.plan = excel_io.plan_workbook(slot.path, sheets=slot.sheets)
            now = slot.current_header_rows()
            if slot.header_rows is not None and now is not None and slot.header_rows != now:
                state.legacy_reason = "원본 변경"
        apply_plan_policy(state)

    def _mark_legacy(self, job_id: str) -> None:
        try:
            with self.session_factory() as s:
                job = s.get(models.Job, job_id)
                if job is not None:
                    job.legacy = True
                    s.commit()
        except Exception as exc:
            log.warning("이전 버전 작업 표시 실패: %s", exc.__class__.__name__)

    # -- 영속화 ---------------------------------------------------------- #

    def persist(self, state: JobState, db: WorkDB | None = None, *, status: str | None = None,
                downloaded: bool = False) -> None:
        """작업 DB meta 'job_state' 와 app.db 진행 상태를 함께 기록한다."""
        if state.legacy:
            return
        if db is None:
            # 검수 경로: 삭제 중이거나 삭제된 작업의 행·작업 DB 를 건드리지 않는다
            with self._lock:
                if self._gone(state):
                    return
        checkpoint = state.to_checkpoint(status)
        try:
            if db is not None:
                db.set_meta("job_state", checkpoint)
            else:
                work = WorkDB.open_existing(self.paths.work / f"{state.id}.db")
                if work is not None:
                    try:
                        work.set_meta("job_state", checkpoint)
                    finally:
                        work.close()
        except Exception as exc:
            log.warning("작업 상태 저장 실패: %s (%s)", state.id, exc.__class__.__name__)
        self._save_row(state, status=status, downloaded=downloaded)
        state.persisted_at = time.monotonic()

    def _save_row(self, state: JobState, *, status: str | None = None, downloaded: bool = False) -> None:
        status = status or state.status
        try:
            with self.session_factory() as s:
                job = s.get(models.Job, state.id)
                if job is None:
                    return
                now = _utcnow()
                job.status = status
                job.phase = status if status in ("done", "failed", "cancelled") else state.phase
                job.total_cells = state.total_cells
                job.done_cells = state.done_cells
                job.resumable = state.resumable if status in ("cancelled", "failed") else False
                job.last_activity_at = now
                if downloaded and job.first_download_at is None:
                    job.first_download_at = now
                s.commit()
        except Exception as exc:
            log.warning("작업 진행 상태 기록 실패: %s (%s)", state.id, exc.__class__.__name__)

    def touch(self, job_id: str, *, downloaded: bool = False) -> None:
        """검수·다운로드 활동을 기록한다.

        workflow_lock 을 쥔 채 기록한다. 그동안 삭제는 workflow_lock 을 못 잡아 busy 가 되고,
        삭제가 먼저 시작됐으면(purging) persist 가 건너뛴다. 순서: workflow_lock → _lock(짧게).
        """
        state = self.peek(job_id)
        if state is not None:
            with state.workflow_lock:
                self.persist(state, downloaded=downloaded)

    def _maybe_persist(self, state: JobState, db: WorkDB) -> None:
        if time.monotonic() - state.persisted_at >= PERSIST_INTERVAL:
            self.persist(state, db)

    @lock_job
    def cancel(self, job_id: str) -> bool:
        state = self.get(job_id)
        if not state or state.status not in ("queued", "running"):
            return False
        state.cancel.set()
        return True

    @lock_job
    def resume(self, job_id: str) -> bool:
        """중단·실패한 작업을 처리 안 된 칸부터 이어서 한다.

        엑셀을 다시 읽거나 이미 처리한 칸을 다시 탐지하지 않는다.
        작업 DB 의 cell.processed 가 어디까지 됐는지를 기억한다.
        """
        state = self.get(job_id)
        if not state or state.legacy or state.status not in ("cancelled", "failed"):
            return False
        if not (self.paths.work / f"{job_id}.db").is_file():
            return False
        state.cancel = threading.Event()
        state.error = None
        state.error_code = None
        state.resumed += 1
        state.status = 'queued'
        threading.Thread(
            target=self._run, args=(state,), kwargs={"resume": True},
            daemon=True, name=f"job-{job_id}-resume",
        ).start()
        return True

    def column_rows(self, state: JobState) -> list[dict]:
        """열 판정 결과를 평평한 목록으로. 화면과 처리 기록이 같은 것을 쓴다."""
        out: list[dict] = []
        for slot in state.files:
            if not slot.plan or not slot.plan.ok:
                continue
            for sheet_plan in slot.plan.sheets:
                for col in sheet_plan.columns:
                    out.append(
                        {
                            "file_idx": slot.idx,
                            "file": slot.name,
                            "sheet": sheet_plan.sheet,
                            **col.to_dict(),
                            **({'mode': state.column_actions[(slot.idx, sheet_plan.sheet, col.col_key)]['mode'],
                                'verdict': 'skip' if state.column_actions[(slot.idx, sheet_plan.sheet, col.col_key)]['mode'] in ('keep', 'exclude') else 'freetext'}
                               if state.column_actions and (slot.idx, sheet_plan.sheet, col.col_key) in state.column_actions else {}),
                        }
                    )
        return out

    # -- 실행 ---------------------------------------------------------- #

    def _run(self, state: JobState, *, resume: bool = False) -> None:
        state.status = "running"
        state.workflow = {}
        if not resume:
            state.started_at = time.time()
            state.started_dt = datetime.now()
        else:
            # 이어서 할 때는 경과 시간을 이어 센다
            state.started_at = time.time() - state.elapsed
            state.finished_at = 0.0
        db = WorkDB(self.paths.work / f"{state.id}.db")
        db.set_meta('upload_paths', [str(f.path.resolve()) for f in state.files])
        self.persist(state, db)

        try:
            try:
                engine = self.get_engine(state.engine_name)
            except Exception as exc:
                logging_setup.event(log, "engine_load_failed", logging.ERROR, code=errors.E_ENGINE_LOAD)
                raise errors.JobError(errors.E_ENGINE_LOAD) from exc
            state.engine_name = engine.name
            state.engine_version = engine.version
            engine_meta = engine.describe()
            if resume:
                # 재개할 때는 처음 기록한 검수 기준표를 그대로 쓴다(같은 작업 안에서 기준이 바뀌지 않게)
                previous = db.get_meta("engine")
                if isinstance(previous, dict) and previous.get("name") == engine_meta["name"]:
                    engine_meta.pop("review_below", None)
                    if previous.get("review_below") is not None:
                        engine_meta["review_below"] = previous["review_below"]
            db.set_meta("engine", engine_meta)
            db.set_meta("mask_style", state.mask_style)

            if resume:
                state.total_cells, state.done_cells = db.count_cells()
                state.message = f"이어서 처리 — 남은 {state.total_cells - state.done_cells:,}칸"
                log.info("작업 재개: %s (%d칸 남음)", state.id, state.total_cells - state.done_cells)
            else:
                self._plan(state, db)
            if state.cancel.is_set():
                self._finish(state, db, "cancelled")
                return

            self._detect(state, db, engine)
            if state.cancel.is_set():
                self._finish(state, db, "cancelled")
                return

            self._write(state, db)
            self._finish(state, db, "done")

        except Exception as exc:
            code = errors.code_of(exc)
            log.exception("작업 실패: %s (%s)", state.id, code, extra={"code": code})
            state.error_code = code
            state.error = errors.message(code)
            self._finish(state, db, "failed")

    # 1단계 — 열 판정과 셀 수집
    #
    # 파일을 먼저 전부 읽고, 같은 양식끼리 묶어 판정을 통일한 다음 셀을 모은다.
    # 파일마다 따로 판정하면 같은 양식인데 결과가 달라질 수 있다 (표본 수 차이).
    def _plan(self, state: JobState, db: WorkDB) -> None:
        state.phase = 'reading'
        state.message = "파일을 읽고 열 성격을 판정하는 중"

        # 1패스 — 파일별로 읽는다
        for slot in state.files:
            if state.cancel.is_set():
                return
            state.current = slot.name
            slot.plan = excel_io.plan_workbook(slot.path, sheets=slot.sheets)
            if not slot.plan.ok:
                slot.status = "skipped"
                slot.error = slot.plan.error
                slot.error_code = errors.E_READ
                log.warning("파일 건너뜀: file#%d (%s)", slot.idx, errors.E_READ,
                            extra={"code": errors.E_READ})

        # 2·3패스 — 같은 양식끼리 묶어 한 번만 판정하고, 사람이 바꾼 판정을 덮어쓴다
        state.manual_columns += apply_plan_policy(state)

        # 4패스 — 셀을 모은다
        for slot in state.files:
            if state.cancel.is_set():
                return
            if slot.status == "skipped" or not slot.plan:
                continue
            state.current = slot.name
            for sheet_plan in slot.plan.sheets:
                db.save_profiles(slot.idx, sheet_plan.sheet, sheet_plan.columns)
            if state.column_actions is None and not any(sp.target_columns for sp in slot.plan.sheets):
                slot.status = "skipped"
                slot.error_code = errors.E_NO_TEXT_COLUMNS
                slot.error = errors.message(errors.E_NO_TEXT_COLUMNS)
                continue
            if state.column_actions is not None:
                # 유지 후보도 수집해 검사한다. 원본 파일과 최종 선택 정책은 변경하지 않는다.
                saved = [(c, c.verdict) for sp in slot.plan.sheets for c in sp.columns]
                try:
                    # 시트 제외('exclude') 열은 읽지 않는다. 검사도, 경고도 없고 원본 그대로 남는다
                    for sp in slot.plan.sheets:
                        for c in sp.columns:
                            mode = state.column_actions.get((slot.idx, sp.sheet, c.col_key), {}).get('mode')
                            c.verdict = 'skip' if mode == 'exclude' else 'freetext'
                    cells = excel_io.read_cells(slot.path, slot.plan)
                finally:
                    for c, verdict in saved: c.verdict = verdict
                db.add_cells(slot.idx, cells)
                slot.rows = len({(c.sheet, c.row) for c in cells})
            else:
                db.add_cells(slot.idx, excel_io.read_cells(slot.path, slot.plan))
                slot.rows = slot.plan.total_rows

        db.set_meta('column_actions', [{"file_idx": fi, "sheet": sheet, "col_key": col, **p}
                                     for (fi, sheet, col), p in (state.column_actions or {}).items()])

        state.total_cells, state.done_cells = db.count_cells()
        self.persist(state, db)
        if state.total_cells == 0:
            raise errors.JobError(errors.E_NO_CELLS)

    # 2단계 — 엔진 탐지
    def _detect(self, state: JobState, db: WorkDB, engine: MaskingEngine) -> None:
        state.phase = 'masking'
        state.message = "개인정보를 찾는 중"
        name_by_idx = {s.idx: s.name for s in state.files}
        # 확신도 검수 기준은 작업 DB meta 'engine' 에 저장한 표를 쓴다(재개 후에도 같다)
        review_below = safety.review_below_of(db)

        while True:
            if state.cancel.is_set():
                return
            batch = db.pending_cells(config.BATCH_SIZE)
            if not batch:
                break
            batch_started = time.perf_counter()

            full = {c.id: safety.policy_for(state, c) for c in batch if safety.policy_for(state, c).get('mode') == 'full'}
            # 고정 양식 유지 열은 엔진에 넣지 않고 내장 정규식으로만 검사한다(원문 유지, 경고용)
            soft = {c.id for c in batch if c.id not in full and safety.policy_for(state, c).get('mode') == 'keep'
                    and safety.policy_for(state, c).get('scan') == 'regex_soft'}
            engine_cells = [c for c in batch if c.id not in full and c.id not in soft]
            texts = [c.text for c in engine_cells]
            def detect_checked(values):
                import math
                raw = engine.detect(values)
                if not isinstance(raw, list) or len(raw) != len(values):
                    raise ValueError('탐지 엔진 응답의 항목 수가 올바르지 않습니다.')
                for text, spans in zip(values, raw):
                    if not isinstance(spans, list) or any(not isinstance(s, Span) or s.type not in engine.types or
                        s.start < 0 or s.end > len(text) or s.end <= s.start or not math.isfinite(s.score) or not 0 <= s.score <= 1 for s in spans):
                        raise ValueError('탐지 엔진 응답의 범위 또는 유형이 올바르지 않습니다.')
                return sanitize(values, raw, engine.types, engine_name=engine.name)
            try:
                results = detect_checked(texts) if texts else []
            except Exception:
                log.warning("탐지 배치 실패, 건별 재시도")
                results = []
                for t in texts:
                    try:
                        results.extend(detect_checked([t]))
                    except Exception:
                        db.commit()
                        raise errors.JobError(errors.E_ENGINE_RUN) from None

            by_id = dict(zip([c.id for c in engine_cells], results))
            soft_cells = [c for c in batch if c.id in soft]
            by_id.update(zip([c.id for c in soft_cells], regex_only.Engine().detect([c.text for c in soft_cells])))
            for cell in batch:
                policy = safety.policy_for(state, cell)
                spans = [Span(0, len(cell.text), full[cell.id]['pii_type'], 1.0)] if cell.id in full else by_id[cell.id]
                result = masking.apply_spans(cell.text, spans, style=state.mask_style)
                v = verify.verify_cell(
                    cell.text,
                    result.text,
                    span_count=len(spans),
                    damage_ratio=result.damage_ratio,
                    span_scores=[(s.type, s.score) for s in spans],
                    review_below=review_below,
                )
                db.save_result(
                    cell.id, spans,
                    flags=v.flags, reason=v.reason, damage_ratio=result.damage_ratio,
                )
                db.conn.execute('UPDATE cell SET detection_status=? WHERE id=?',
                                ('whole_cell' if cell.id in full else 'detected' if spans else 'none_detected', cell.id))
                if cell.id in full:
                    db.conn.execute("UPDATE span SET origin='policy' WHERE cell_id=?", (cell.id,))
                if cell.id in soft:
                    db.conn.execute("UPDATE span SET origin='regex_soft', state='released' WHERE cell_id=?", (cell.id,))
                elif policy.get('mode') == 'keep':
                    db.conn.execute("UPDATE span SET state='released' WHERE cell_id=? AND origin='model'", (cell.id,))
                if state.column_actions is not None:
                    result, flags, reason, required, hard = safety.check_cell(state, db, cell)
                    db.update_review(cell.id, flags, reason, result.damage_ratio, required)
                state.span_count += len(db.active_spans(cell.id))
                state.total_chars += len(cell.text)
                state.masked_chars += result.masked_chars
                if v.needs_review:
                    state.review_items.append(
                        {
                            "file": name_by_idx.get(cell.file_idx, "?"),
                            "sheet": cell.sheet,
                            "row": cell.row_no,
                            "col_key": cell.col_key,
                            "reason": v.reason,
                            "flags": v.flags,
                            "damage_ratio": round(result.damage_ratio, 4),
                            "span_count": len(spans),
                        }
                    )
            db.commit()
            logging_setup.event(log, "batch_done", cells=len(batch),
                                ms=int((time.perf_counter() - batch_started) * 1000))
            state.total_cells, state.done_cells = db.count_cells()
            state.current = f"{batch[-1].sheet} {batch[-1].row_no}행"
            self._maybe_persist(state, db)

    # 3단계 — 엑셀 산출 · 통합
    def _write(self, state: JobState, db: WorkDB) -> None:
        state.phase = 'writing'
        state.message = "마스킹된 엑셀을 만드는 중"
        out_dir = self.paths.outputs / state.id
        out_dir.mkdir(parents=True, exist_ok=True)

        # 셀을 한꺼번에 들지 않는다. 1만 행이면 2만 칸이다
        by_file: dict[int, dict[tuple[str, int, int], str]] = {}
        for cell in db.iter_cells():
            spans = db.active_spans(cell.id)
            masked = masking.apply_spans(cell.text, spans, style=state.mask_style).text
            by_file.setdefault(cell.file_idx, {})[(cell.sheet, cell.row_no, cell.col_index)] = masked

        for slot in state.files:
            if slot.status == "skipped":
                continue
            dst = out_dir / f"{slot.idx}_{Path(slot.name).stem}_마스킹_r{db.edit_count()}.xlsx"
            try:
                excel_io.write_masked(slot.path, dst, by_file.get(slot.idx, {}))
                slot.out_path = dst
                slot.status = "done"
            except Exception:
                slot.status = "skipped"
                slot.error_code = errors.E_WRITE
                slot.error = errors.message(errors.E_WRITE)
                log.exception("산출 실패: file#%d", slot.idx, extra={"code": errors.E_WRITE})

        done = [(s.out_path, s.name) for s in state.files if s.out_path]

        # 통합본 — 파일이 둘 이상일 때만 의미가 있다
        if len(done) > 1:
            state.message = "통합 엑셀을 만드는 중"
            try:
                dst = out_dir / f"{state.id}_통합_마스킹_r{db.edit_count()}.xlsx"
                # '처리하지 않음' 시트는 결과 파일에 원본 그대로 있으므로 통합본에는 넣지 않는다
                info = combine.combine(done, dst, skip_sheets=safety.excluded_sheets(state))
                state.combined_path = dst
                state.combined_note = f"{info['note']} 총 {info['rows']:,}행"
            except Exception as exc:
                log.warning("통합 실패: %s", exc.__class__.__name__, extra={"code": errors.E_WRITE})
                # 예외 문구에는 셀 내용이나 산출 경로(원래 파일명)가 섞일 수 있어 코드 문구만 쓴다
                state.combined_note = f"통합하지 못했습니다. {errors.message(errors.E_WRITE)}"
        db.set_meta('output_revision', db.edit_count())
        db.set_meta('validation', {})
        self.persist(state, db)

    # 마무리
    @lock_state
    def _finish(self, state: JobState, db: WorkDB, status: str) -> None:
        state.finished_at = time.time()
        state.finished_dt = datetime.now()
        state.current = ""
        state.message = {
            "done": "완료",
            "cancelled": "사용자가 중단했습니다",
            "failed": "실패",
        }.get(status, status)

        try:
            counts = db.type_counts()
            state.resumable = status in ("cancelled", "failed") and db.pending_count() > 0
        except Exception:
            counts = {}

        try:
            db.set_meta("job_state", state.to_checkpoint(status))
        except Exception as exc:
            log.warning("작업 상태 저장 실패: %s (%s)", state.id, exc.__class__.__name__)

        with self.session_factory() as s:
            job = s.get(models.Job, state.id)
            if job:
                job.status = status
                job.phase = status
                job.total_cells = state.total_cells
                job.done_cells = state.done_cells
                job.resumable = state.resumable
                job.last_activity_at = _utcnow()
                job.finished_at = datetime.now(timezone.utc)
                job.elapsed_ms = int(state.elapsed * 1000)
                job.engine_name = state.engine_name
                job.engine_version = state.engine_version
                job.row_count = sum(f.rows for f in state.files)
                job.cell_count = state.total_cells
                job.span_count = state.span_count
                job.flagged_count = len(state.review_items)
                job.skipped_count = sum(1 for f in state.files if f.status == "skipped")
                job.error = errors.normalize(state.error_code)
                # 다시 끝날 때(이어하기) 행이 쌓이지 않게 지우고 다시 넣는다(F3)
                s.query(models.JobStat).filter(models.JobStat.job_id == state.id).delete(synchronize_session=False)
                s.query(models.JobFile).filter(models.JobFile.job_id == state.id).delete(synchronize_session=False)
                for typ, n in counts.items():
                    s.add(models.JobStat(job_id=state.id, type=typ, count=n))
                # 원래 파일명·출력 파일명·오류 문구는 app.db 에 남기지 않는다(S4)
                for f in state.files:
                    s.add(
                        models.JobFile(
                            job_id=state.id, idx=f.idx, filename=f"file#{f.idx}", rows=f.rows,
                            status=f.status, error=errors.normalize(f.error_code),
                            out_name=f"file#{f.idx}" if f.out_path else None,
                        )
                    )
                detail = f"파일 {len(state.files)}개 · 셀 {state.total_cells}"
                if job.error:
                    detail += f" · {job.error}"
                s.add(models.Audit(job_id=state.id, action=f"job_{status}", detail=detail))
                s.commit()

        logging_setup.event(log, "job_finished", status=status, cells=state.total_cells,
                            elapsed_ms=int(state.elapsed * 1000), code=state.error_code)
        db.commit()
        # 작업 DB는 바로 지우지 않는다. 검수 화면(M3)에서 필요하다.
        db.close()
        # 기록 저장과 DB 연결 해제가 끝난 뒤에만 완료 상태를 공개한다.
        state.phase = status
        state.status = status
