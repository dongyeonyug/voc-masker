"""작업 데이터 파기 — 보관 정책, 판정, 단일 삭제 경로.

작업 DB(work/<job>.db)와 산출물(outputs/<job>/), 원본 업로드(uploads/)에는 개인정보가 들어 있다.
처리 기록(app.db)은 남기고 전자만 지운다.

보관 정책 (settings.key='retention'): immediate | 1 | 3 | 7 | never, 기본 7
 - n일: 마지막 활동(last_activity_at, 없으면 작업 번호 시각) 뒤 n일이 지나면 삭제
 - immediate: 첫 다운로드가 있으면 max(첫 다운로드, 마지막 활동) + 10분,
   없으면 마지막 활동 + 24시간
 - never: 작업은 지우지 않는다(/api/data 에 경고)
 - 시작하지 않은 업로드와 고아 작업 파일: max(정책 기간, 1시간). immediate 는 24시간,
   never 는 최소 유예 1시간. PlanStore 가 참조하는 업로드는 지우지 않는다
 - queued/running 작업은 어떤 경우에도 지우지 않는다

삭제는 모두 purge_job_safely() 하나를 거친다(주기 sweep, 즉시 정책, 수동 삭제, 전체 삭제).

잠금 획득 순서 (이 순서를 거스르는 경로를 만들지 않는다)
  PURGE_LOCK
    → JobRunner._lock        (짧게: purging 등록·해제, self.jobs/_missing 조작만)
    → _restore_locks[id]     (진행 중인 복원이 끝나기를 기다렸다가 바로 놓는다. 시간 제한 있음)
    → state.workflow_lock    (non-blocking. 못 잡으면 sweep 은 이번 주기 건너뜀, 수동 삭제는 409)
  JobRunner._lock 은 잎(leaf) 잠금이다. 쥐고 있는 동안 다른 잠금을 기다리지 않는다. 그래서
  workflow_lock 을 쥔 채 _lock 을 짧게 잡는 것(touch → persist, 삭제 중 _memory_refs)은 허용된다.
  반대로 _lock 을 쥔 채 workflow_lock 이나 PURGE_LOCK 을 잡는 경로는 만들지 않는다.
  복원 경로(get)는 _lock(짧게) → _restore_locks[id] 순서이고 PURGE_LOCK·workflow_lock 을 잡지
  않는다. purging 에 있는 동안 get() 은 None 이다.

불변식: 삭제 상태는 app.db(purge_state)가 진실이다. 삭제 경로는 작업 DB 를 복원하거나
open_existing 으로 열지 않는다. 업로드 참조는 app.db job_upload 로 읽고, job_upload 가 없는
legacy 작업만 raw sqlite3 mode=ro 로 meta.upload_paths 를 읽는다.
"""
from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from .. import config
from ..store import models
from .ids import inside, is_job_id, validate_job_id

log = logging.getLogger(__name__)

#: 모든 삭제를 한 줄로 세운다
PURGE_LOCK = threading.Lock()

POLICIES = ("immediate", "1", "3", "7", "never")
DEFAULT_POLICY = str(config.PURGE_AFTER_DAYS)
SETTING_KEY = "retention"

IMMEDIATE_AFTER_DOWNLOAD = timedelta(minutes=10)
IMMEDIATE_UNDOWNLOADED = timedelta(hours=24)
UPLOAD_MIN_GRACE = timedelta(hours=1)
#: Windows 파일 잠금 대비 재시도 간격(초). 첫 시도 + 3회
BACKOFF = (0.1, 0.3, 1.0)
#: 진행 중인 복원을 기다리는 최대 시간(초). 넘으면 busy
RESTORE_WAIT = 30.0
ACTIVE = ("queued", "running")

E_PURGE_PARTIAL = "E_PURGE_PARTIAL"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime, what: str) -> datetime:
    # -O 로 실행해도 검사되도록 assert 문 대신 직접 던진다
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise AssertionError(f"{what}: 시간대가 있는(UTC) datetime 이어야 합니다")
    return value.astimezone(timezone.utc)


def _now(clock: Callable[[], datetime]) -> datetime:
    return _aware(clock(), "clock()")


# --------------------------------------------------------------------- #
# 정책 설정


def _read_policy(session) -> str:
    row = session.get(models.Setting, SETTING_KEY)
    value = (row.value if row else "") or DEFAULT_POLICY
    return value if value in POLICIES else DEFAULT_POLICY


def get_policy(session_factory) -> str:
    try:
        with session_factory() as s:
            return _read_policy(s)
    except Exception as exc:
        log.warning("보관 정책을 읽지 못했습니다: %s", exc.__class__.__name__)
        return DEFAULT_POLICY


def set_policy(session_factory, value: str) -> str:
    value = str(value).strip()
    if value not in POLICIES:
        raise ValueError(f"보관 정책은 {', '.join(POLICIES)} 중 하나여야 합니다")
    with session_factory() as s:
        row = s.get(models.Setting, SETTING_KEY)
        if row is None:
            s.add(models.Setting(key=SETTING_KEY, value=value))
        else:
            row.value = value
        s.add(models.Audit(action="retention_set", detail=value))
        s.commit()
    return value


def policy_reason(policy: str) -> str:
    """app.db purge_reason 값. routes._purge_reason_text 가 이 형식을 읽는다."""
    return "immediate" if policy == "immediate" else f"retention:{policy}"


# --------------------------------------------------------------------- #
# 판정 (모두 UTC-aware 만 받는다)


def _parse_job_time(job_id: str) -> datetime | None:
    """작업 번호는 20261012_013000_ab12 형식이다(로컬 벽시계, naive)."""
    try:
        return datetime.strptime(job_id[:15], "%Y%m%d_%H%M%S")
    except Exception:
        return None


def job_time_utc(job_id: str) -> datetime | None:
    """작업 번호의 로컬 시각을 UTC 로. naive 는 로컬 시각으로 보고 변환한다."""
    stamp = _parse_job_time(job_id)
    return stamp.astimezone(timezone.utc) if stamp else None


def reference_time(job_id: str, last_activity_at: datetime | None) -> datetime | None:
    if last_activity_at is not None:
        return _aware(last_activity_at, "last_activity_at")
    return job_time_utc(job_id)


def job_expires_at(policy: str, *, job_id: str, status: str | None,
                   last_activity_at: datetime | None,
                   first_download_at: datetime | None) -> datetime | None:
    """이 시각이 지나면 삭제 대상. None 이면 지우지 않는다."""
    if status in ACTIVE or policy == "never":
        return None
    ref = reference_time(job_id, last_activity_at)
    if ref is None:
        return None
    if policy == "immediate":
        if first_download_at is not None:
            return max(_aware(first_download_at, "first_download_at"), ref) + IMMEDIATE_AFTER_DOWNLOAD
        return ref + IMMEDIATE_UNDOWNLOADED
    return ref + timedelta(days=int(policy))


def job_expired(policy: str, now: datetime, *, job_id: str, status: str | None,
                last_activity_at: datetime | None = None,
                first_download_at: datetime | None = None) -> bool:
    now = _aware(now, "now")
    at = job_expires_at(policy, job_id=job_id, status=status,
                        last_activity_at=last_activity_at, first_download_at=first_download_at)
    return at is not None and now > at


def file_grace(policy: str) -> timedelta:
    """시작하지 않은 업로드·고아 작업 파일의 유예. 최소 1시간."""
    if policy == "immediate":
        return IMMEDIATE_UNDOWNLOADED
    if policy == "never":
        return UPLOAD_MIN_GRACE
    return max(timedelta(days=int(policy)), UPLOAD_MIN_GRACE)


def file_expired(policy: str, now: datetime, reference: datetime) -> bool:
    now = _aware(now, "now")
    return now - _aware(reference, "reference") > file_grace(policy)


def _mtime_utc(path: Path) -> datetime:
    return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)


# --------------------------------------------------------------------- #
# 목록


@dataclass
class Retained:
    job_id: str
    created_at: datetime | None
    bytes: int
    has_work_db: bool
    has_outputs: bool
    age_days: float

    def to_dict(self) -> dict:
        return {
            "job_id": self.job_id,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "bytes": self.bytes,
            "age_days": round(self.age_days, 1),
            "has_work_db": self.has_work_db,
            "has_outputs": self.has_outputs,
        }


def _work_files(paths: config.Paths, job_id: str) -> list[Path]:
    base = inside(paths.work, f"{validate_job_id(job_id)}.db")
    return [Path(str(base) + s) for s in ("", "-wal", "-shm")]


def _disk_ids(paths: config.Paths) -> set[str]:
    ids: set[str] = set()
    # 형식이 틀린 이름은 작업이 아니므로 무시한다 (경로 탈출 방지)
    for p in paths.work.glob("*.db"):
        if is_job_id(p.stem):
            ids.add(p.stem)
    if paths.outputs.is_dir():
        for d in paths.outputs.iterdir():
            if d.is_dir() and is_job_id(d.name):
                ids.add(d.name)
    return ids


def list_retained(paths: config.Paths) -> list[Retained]:
    """개인정보가 남아 있는 작업 목록. 화면의 '보관 중인 데이터'가 이걸 쓴다."""
    now = datetime.now()
    out: list[Retained] = []
    for job_id in sorted(_disk_ids(paths), reverse=True):
        size = 0
        work = [p for p in _work_files(paths, job_id) if p.exists()]
        for p in work:
            size += p.stat().st_size
        out_dir = paths.outputs / job_id
        has_out = out_dir.is_dir()
        if has_out:
            size += sum(f.stat().st_size for f in out_dir.rglob("*") if f.is_file())
        stamp = _parse_job_time(job_id)
        age = (now - stamp).total_seconds() / 86400 if stamp else 0.0
        out.append(Retained(job_id=job_id, created_at=stamp, bytes=size,
                            has_work_db=bool(work), has_outputs=has_out, age_days=age))
    return out


# --------------------------------------------------------------------- #
# 업로드 참조


def _uri(db_path: Path, mode: str) -> str:
    """sqlite URI. '#', '%', 공백, 한글이 든 경로도 퍼센트 인코딩한다(work_db.open_existing 과 같다)."""
    return Path(db_path).resolve().as_uri() + f"?mode={mode}"


def _upload_refs(db_path: Path) -> set[str]:
    """legacy 작업 DB 의 meta.upload_paths. raw sqlite3 mode=ro 로만 연다(복원·마이그레이션 없음)."""
    if not db_path.is_file():
        return set()
    try:
        with closing(sqlite3.connect(_uri(db_path, "ro"), uri=True, timeout=1)) as conn:
            row = conn.execute("SELECT value FROM meta WHERE key='upload_paths'").fetchone()
            return set(json.loads(row[0])) if row else set()
    except (sqlite3.Error, ValueError, TypeError):
        return set()


def _names(paths: config.Paths, values) -> set[str]:
    """uploads/ 바로 아래 파일 이름만 남긴다."""
    root = paths.uploads.resolve()
    out = set()
    for v in values:
        try:
            p = Path(v).resolve()
        except (OSError, TypeError, ValueError):
            continue
        if p.parent == root:
            out.add(p.name)
    return out


def _plan_refs(paths: config.Paths, plans) -> set[str]:
    if plans is None:
        return set()
    lock = getattr(plans, "_lock", None)
    store = getattr(plans, "_plans", {})
    if lock is not None:
        with lock:
            items = list(store.values())
    else:
        items = list(store.values())
    return _names(paths, [f.path for plan in items for f in plan.files])


def _memory_refs(paths: config.Paths, runner, exclude: str | None) -> set[str]:
    if runner is None:
        return set()
    with runner._lock:
        states = [st for jid, st in runner.jobs.items() if jid != exclude]
    return _names(paths, [slot.path for st in states for slot in st.files])


def _referenced_uploads(paths: config.Paths, session, *, exclude: str | None = None,
                        runner=None, plans=None) -> set[str]:
    """다른 작업·계획이 참조하는 업로드 이름(exclude 작업 제외)."""
    purged = {jid for (jid,) in session.query(models.Job.id).filter(models.Job.purge_state == "purged")}
    names: set[str] = set()
    with_rows: set[str] = set()
    for jid, name in session.query(models.JobUpload.job_id, models.JobUpload.upload_name):
        with_rows.add(jid)
        if jid != exclude and jid not in purged:
            names.add(name)
    # job_upload 가 없는 legacy 작업만 작업 DB 를 raw ro 로 읽는다
    for db in paths.work.glob("*.db"):
        jid = db.stem
        if is_job_id(jid) and jid != exclude and jid not in with_rows:
            names |= _names(paths, _upload_refs(db))
    names |= _plan_refs(paths, plans)
    names |= _memory_refs(paths, runner, exclude)
    return names


# --------------------------------------------------------------------- #
# 단일 삭제 경로


@dataclass
class PurgeResult:
    job_id: str
    #: purged | pending | busy | active | nothing
    outcome: str
    removed: list[str] = field(default_factory=list)


def _retry(action: Callable[[], None]) -> bool:
    for wait in (*BACKOFF, None):
        try:
            action()
            return True
        except FileNotFoundError:
            return True
        except OSError:
            if wait is None:
                return False
            time.sleep(wait)
    return False


def _checkpoint(db_path: Path) -> None:
    """WAL 을 본 파일에 합치고 닫는다. 깨진 파일이면 그냥 넘어간다."""
    if not db_path.is_file():
        return
    try:
        with closing(sqlite3.connect(_uri(db_path, "rw"), uri=True, timeout=1)) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error:
        pass


def _delete_files(paths: config.Paths, job_id: str, uploads: list[Path]) -> tuple[list[str], list[Path]]:
    """삭제 순서: 업로드 → outputs/<id> → 작업 DB. 돌려주는 값: (지운 항목, 남은 경로)."""
    removed: list[str] = []
    for target in uploads:
        if target.exists() and _retry(target.unlink):
            removed.append("upload")

    out_dir = inside(paths.outputs, job_id)
    if out_dir.exists():
        def rm():
            if out_dir.exists():
                shutil.rmtree(out_dir)
        if _retry(rm):
            removed.append("outputs/")

    # 업로드가 남았으면 DB 를 지우지 않는다. 다시 시도할 때 legacy 참조를 다시 읽어야 한다
    if not any(t.exists() for t in uploads):
        files = _work_files(paths, job_id)
        _checkpoint(files[0])
        for p in files:
            if p.exists() and _retry(p.unlink):
                removed.append(p.name[len(job_id):] or ".db")

    left = [p for p in (*uploads, out_dir, *_work_files(paths, job_id)) if p.exists()]
    return removed, left


def purge_job_safely(job_id: str, reason: str, clock: Callable[[], datetime], *,
                     paths: config.Paths, session_factory, runner=None, plans=None) -> PurgeResult:
    """한 작업의 개인정보를 지운다. 처리 기록(job, job_stat, audit)은 남긴다.

    reason: 'retention:<n>' | 'immediate' | 'user'
    결과: purged(전부 지움) | pending(일부 남음, 다음 sweep 재시도) | busy(작업 사용 중)
          | active(queued/running) | nothing(지울 것이 없음)
    """
    validate_job_id(job_id)
    now = _now(clock)
    with PURGE_LOCK:
        restore_lock = None
        if runner is not None:
            with runner._lock:
                runner.purging.add(job_id)
                restore_lock = runner._restore_locks.get(job_id)
        held = None
        outcome = "nothing"
        removed: list[str] = []
        try:
            # 이미 시작된 복원이 있으면 끝나기를 기다린다. 끝난 복원은 purging 을 보고 등록하지 않는다
            if restore_lock is not None:
                if not restore_lock.acquire(timeout=RESTORE_WAIT):
                    outcome = "busy"
                    return PurgeResult(job_id, outcome)
                restore_lock.release()

            state = runner.peek(job_id) if runner is not None else None
            if state is not None:
                if not state.workflow_lock.acquire(blocking=False):
                    outcome = "busy"
                    return PurgeResult(job_id, outcome)
                held = state.workflow_lock

            # 잠금 안에서 다시 확인한다
            with session_factory() as s:
                row = s.get(models.Job, job_id)
                row_status = row.status if row else None
                row_purged = bool(row) and (row.purge_state == "purged")
                if state is not None and state.status in ACTIVE or row_status in ACTIVE:
                    outcome = "active"
                    return PurgeResult(job_id, outcome)
                # sweep 이 고른 뒤에 검수·다운로드가 있었으면 이제 만료가 아니다. 새로 판정한다
                # (이미 삭제를 시작한 작업(purge_state != none)과 사용자 직접 삭제는 그대로 진행)
                if (reason != "user" and row is not None and (row.purge_state or "none") == "none"
                        and not job_expired(_read_policy(s), now, job_id=job_id, status=row.status,
                                            last_activity_at=row.last_activity_at,
                                            first_download_at=row.first_download_at)):
                    outcome = "nothing"
                    return PurgeResult(job_id, outcome)
                # app.db 값도 uploads/ 바로 아래 이름만 믿는다('../x', 구분자, 절대 경로는 버린다)
                own = _names(paths, [paths.uploads / n for (n,) in
                                     s.query(models.JobUpload.upload_name).filter_by(job_id=job_id) if n])
                if not own:
                    own = _names(paths, _upload_refs(_work_files(paths, job_id)[0]))
                    if not own and state is not None:
                        own = _names(paths, [slot.path for slot in state.files])
                others = _referenced_uploads(paths, s, exclude=job_id, runner=runner, plans=plans)

            uploads = [paths.uploads / n for n in sorted(own - others)]
            exists_before = any(p.exists() for p in (*uploads, paths.outputs / job_id, *_work_files(paths, job_id)))
            if not exists_before and (row is None or row_purged):
                outcome = "nothing"
                return PurgeResult(job_id, outcome)

            removed, left = _delete_files(paths, job_id, uploads)
            outcome = "pending" if left else "purged"
            _record(session_factory, job_id, reason, now, outcome, removed, left)
            if outcome == "pending":
                log.warning("작업 데이터 일부를 지우지 못했습니다: %s (%d개 남음)", job_id, len(left))
            return PurgeResult(job_id, outcome, removed)
        finally:
            if held is not None:
                held.release()
            if runner is not None:
                # workflow_lock 을 놓은 뒤에 _lock 을 짧게 잡는다
                with runner._lock:
                    runner.purging.discard(job_id)
                    if outcome in ("purged", "pending"):
                        runner.jobs.pop(job_id, None)
                        runner._missing.add(job_id)
                        # _missing 에 넣은 뒤라 새 get() 은 복원 락을 다시 만들지 않는다
                        runner._drop_restore_lock(job_id)


def _record(session_factory, job_id, reason, now, outcome, removed, left) -> None:
    with session_factory() as s:
        job = s.get(models.Job, job_id)
        if outcome == "purged":
            if job is not None:
                job.purge_state = "purged"
                job.purged_at = now
                job.purge_reason = reason
                s.query(models.JobUpload).filter_by(job_id=job_id).delete(synchronize_session=False)
            s.add(models.Audit(job_id=job_id, action="purged", detail=f"{reason} · {len(removed)}개 항목"))
        else:
            if job is not None:
                job.purge_state = "pending"
                job.purge_attempts = (job.purge_attempts or 0) + 1
                job.purge_reason = job.purge_reason or reason
            s.add(models.Audit(job_id=job_id, action="purge_failed", detail=E_PURGE_PARTIAL))
        s.commit()


# --------------------------------------------------------------------- #
# sweep


def sweep_once(clock: Callable[[], datetime], *, paths: config.Paths, session_factory,
               runner=None, plans=None, policy: str | None = None) -> dict:
    """보관 정책에 따라 한 번 정리한다. app.db 만 조회한다(legacy 참조만 raw ro)."""
    now = _now(clock)
    policy = policy or get_policy(session_factory)
    if policy not in POLICIES and not (policy.isdigit() and int(policy) > 0):
        raise ValueError(f"알 수 없는 보관 정책: {policy}")
    result = {"policy": policy, "purged": [], "pending": [], "busy": [], "uploads": 0}

    def run(job_id: str, reason: str) -> None:
        try:
            got = purge_job_safely(job_id, reason, clock, paths=paths, session_factory=session_factory,
                                   runner=runner, plans=plans)
        except Exception as exc:
            log.warning("작업 데이터 삭제 실패: %s (%s)", job_id, exc.__class__.__name__)
            result["pending"].append(job_id)
            return
        if got.outcome in ("purged", "pending", "busy"):
            result[got.outcome].append(job_id)

    targets: list[tuple[str, str]] = []
    with session_factory() as s:
        known = {jid for (jid,) in s.query(models.Job.id)}
        rows = s.query(models.Job).filter(models.Job.purge_state != "purged").all()
        for row in rows:
            if not is_job_id(row.id):
                continue
            if row.purge_state == "pending":
                targets.append((row.id, row.purge_reason or policy_reason(policy)))
            elif job_expired(policy, now, job_id=row.id, status=row.status,
                             last_activity_at=row.last_activity_at,
                             first_download_at=row.first_download_at):
                targets.append((row.id, policy_reason(policy)))
    for job_id, reason in targets:
        run(job_id, reason)

    # 고아 작업 파일(app.db 행 없음): 작업 번호 시각과 파일 mtime 중 이른 쪽 기준
    memory = set()
    if runner is not None:
        with runner._lock:
            memory = set(runner.jobs)
    for job_id in sorted(_disk_ids(paths) - known - memory):
        stamps = [_mtime_utc(p) for p in (*_work_files(paths, job_id), paths.outputs / job_id) if p.exists()]
        stamp = job_time_utc(job_id)
        if stamp:
            stamps.append(stamp)
        if stamps and file_expired(policy, now, min(stamps)):
            run(job_id, policy_reason(policy))

    # 시작하지 않은 업로드
    if paths.uploads.is_dir():
        with session_factory() as s:
            refs = _referenced_uploads(paths, s, runner=runner, plans=plans)
        for upload in paths.uploads.iterdir():
            try:
                if not upload.is_file() or upload.name in refs:
                    continue
                if file_expired(policy, now, _mtime_utc(upload)) and _retry(upload.unlink):
                    result["uploads"] += 1
            except OSError as exc:
                log.warning("업로드 정리 실패 (%s)", exc.__class__.__name__)

    if result["purged"] or result["uploads"]:
        log.info("보관 정책(%s): 작업 %d개, 업로드 %d개 정리", policy, len(result["purged"]), result["uploads"])
    return result


def start_sweeper(interval: float, *, paths, session_factory, runner=None, plans=None,
                  clock: Callable[[], datetime] = utcnow) -> threading.Event:
    """시작할 때 한 번 정리하고, 데몬 스레드가 interval 초마다 다시 정리한다. 멈추려면 set()."""
    stop = threading.Event()

    def loop() -> None:
        while True:
            try:
                sweep_once(clock, paths=paths, session_factory=session_factory, runner=runner, plans=plans)
            except Exception as exc:
                log.warning("보관 기간 정리 실패: %s", exc.__class__.__name__)
            if stop.wait(interval):
                return

    threading.Thread(target=loop, daemon=True, name="retention-sweep").start()
    return stop


def pending_count(session_factory) -> int:
    with session_factory() as s:
        return s.query(models.Job).filter(models.Job.purge_state == "pending").count()


# --------------------------------------------------------------------- #
# 이전 호출 형태 (테스트·도구). 모두 purge_job_safely 를 거친다


def purge(paths: config.Paths, session_factory, job_id: str, *, runner=None, plans=None) -> list[str]:
    """한 작업을 사용자 삭제로 지운다. 지운 항목 목록을 돌려준다."""
    got = purge_job_safely(job_id, "user", utcnow, paths=paths, session_factory=session_factory,
                           runner=runner, plans=plans)
    return got.removed


def purge_all(paths: config.Paths, session_factory, *, keep_running: set[str] | None = None) -> dict:
    keep = keep_running or set()
    jobs, files = [], 0
    for item in list_retained(paths):
        if item.job_id in keep:
            continue
        got = purge(paths, session_factory, item.job_id)
        if got:
            jobs.append(item.job_id)
            files += len(got)
    return {"jobs": jobs, "files": files}


def sweep(paths: config.Paths, session_factory, *, days: int | None = None) -> dict:
    policy = str(days) if days is not None else None
    got = sweep_once(utcnow, paths=paths, session_factory=session_factory, policy=policy)
    return {"purged": got["purged"], "days": days if days is not None else got["policy"]}
