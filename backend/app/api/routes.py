"""HTTP 엔드포인트.

흐름
  POST /api/plans        파일을 올려 열 판정만 받는다 (아직 처리하지 않음)
  POST /api/jobs         plan_id + 조정값으로 실행한다 (또는 파일을 바로 올려 실행)
  GET  /api/jobs/{id}    진행률
  GET  /api/jobs/{id}/download/...   개별 · 통합 · ZIP
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import threading
import zipfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from fastapi.responses import FileResponse, StreamingResponse, Response

from .. import config, logging_setup
from ..core import masking
from ..engines import regex_only
from ..engines.base import PII_LABELS, SEVERITY, USER_TYPES
from ..engines.registry import E_ENGINE_LOAD
from ..core import grouping
from ..core import column_policy
from ..jobs import errors, retention
from ..jobs.ids import inside, is_job_id
from ..jobs.review import LEGACY_MESSAGE
from ..store import models

log = logging.getLogger(__name__)


def _check_job_id(request: Request) -> None:
    """{job_id} 가 있는 모든 라우트에서 형식을 먼저 확인한다 (경로 탈출 방지)."""
    job_id = request.path_params.get("job_id")
    if job_id is not None and not is_job_id(job_id):
        raise HTTPException(400, "잘못된 작업 번호")


router = APIRouter(prefix="/api", dependencies=[Depends(_check_job_id)])

ALLOWED_SUFFIX = {".xlsx", ".xlsm"}
MAX_UPLOAD_BYTES = 200 * 1024 * 1024
#: 한 번에 올릴 수 있는 파일 수. 처리 시간은 전체 칸 수에 비례하므로 넉넉한 안전선으로 둔다.
#: 화면(frontend/src/App.jsx 의 MAX_FILES)과 같은 값을 쓴다.
MAX_FILES = 10
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DUMMY_WARNING = "실제 모델 없이 규칙 기반 더미 엔진으로 처리합니다. 결과를 반드시 검수해 주세요."
TOO_BIG = "파일이 너무 큽니다 (200MB 초과)"
BAD_OPTIONS = "overrides 또는 sheets 형식이 잘못됐습니다"


def _state(request: Request):
    return request.app.state


PURGE_REASONS = {
    "immediate": "즉시 삭제 정책",
    "user": "사용자 삭제",
}


def _purge_reason_text(reason: str | None) -> str:
    """app.db purge_reason 을 사용자 문구로. 'retention' / 'retention:<n>' / 'immediate' / 'user'."""
    reason = (reason or "").strip()
    if reason.startswith("retention"):
        _, _, days = reason.partition(":")
        n = days if days.isdigit() else str(config.PURGE_AFTER_DAYS)
        return f"보관 기간({n}일) 경과로 삭제"
    if reason in PURGE_REASONS:
        return PURGE_REASONS[reason]
    return reason or "데이터가 삭제되었습니다"


def _job_or_404(request: Request, job_id: str):
    """작업 상태. 없으면 app.db 로 410(삭제·데이터 없음)과 404(모르는 작업)를 가른다."""
    st = _state(request)
    state = st.runner.get(job_id)
    if state:
        return state
    with st.session_factory() as s:
        row = s.get(models.Job, job_id)
        if row is None:
            raise HTTPException(404, "작업을 찾을 수 없습니다")
        purge_state = row.purge_state or "none"
        reason = row.purge_reason
        purged = purge_state == "purged" or row.purged_at is not None
    if purged:
        raise HTTPException(410, {"message": _purge_reason_text(reason), "purge_reason": reason or None})
    if purge_state == "pending" or job_id in st.runner.purging:
        raise HTTPException(410, {"message": "삭제 중인 작업입니다", "purge_reason": reason or None})
    if not inside(st.paths.work, f"{job_id}.db").exists():
        raise HTTPException(410, "데이터가 없습니다")
    policy = retention.get_policy(st.session_factory)
    if policy == "immediate":
        raise HTTPException(410, "즉시 삭제 정책에 따라 열 수 없습니다")
    raise HTTPException(410, f"보관 기간({policy}일)이 지나 열 수 없습니다")


def _reviewable(request: Request, job_id: str):
    """검수·재출력·이어하기 대상. 이전 버전 작업은 삭제만 가능하다(409)."""
    state = _job_or_404(request, job_id)
    if state.legacy:
        raise HTTPException(409, LEGACY_MESSAGE)
    return state


async def _save_uploads(st, files: list[UploadFile]) -> tuple[list[tuple[Path, str]], list[dict]]:
    if len(files) > MAX_FILES:
        raise HTTPException(
            400,
            f"한 번에 올릴 수 있는 파일은 {MAX_FILES}개까지입니다 (올린 파일 {len(files)}개). "
            "나누어 올려 주세요.",
        )
    saved: list[tuple[Path, str]] = []
    rejected: list[dict] = []
    stamp = uuid.uuid4().hex

    for up in files:
        name = Path(up.filename or "unnamed").name
        if Path(name).suffix.lower() not in ALLOWED_SUFFIX:
            rejected.append({"name": name, "reason": "엑셀 파일(.xlsx)이 아닙니다"})
            continue
        # 저장 이름에는 원래 파일명을 넣지 않는다(S4). 원래 이름은 PlanStore(메모리)와
        # 작업 DB job_state 에만 둔다
        dst = st.paths.uploads / f"{stamp}_{len(saved)}{Path(name).suffix.lower()}"
        size = 0
        too_big = False
        try:
            with dst.open("wb") as fh:
                while chunk := await up.read(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_UPLOAD_BYTES:
                        too_big = True
                        raise ValueError(TOO_BIG)
                    fh.write(chunk)
        except Exception:
            dst.unlink(missing_ok=True)
            # 예외 문자열에는 경로가 섞일 수 있으므로 화면에 보이지 않는다
            rejected.append({"name": name, "reason": TOO_BIG if too_big else errors.message(errors.E_UNKNOWN)})
            continue
        saved.append((dst, name))

    return saved, rejected


# --------------------------------------------------------------------- #
# 상태


@router.get("/health")
def health(request: Request) -> dict:
    st = _state(request)
    return {
        "ok": True,
        "app": config.APP_NAME,
        "version": config.APP_VERSION,
        "workflow_api_version": 1,
        "review_ui": "spreadsheet",
        "project_dir": str(config.base_dir()),
        "frontend_dir": str(st.paths.frontend),
        "capabilities": {"spreadsheet_review": True, "column_actions": True, "column_action_scopes": True, "review_confirmation": True, "download_validation": True, "optional_review": True},
        "data_dir": str(st.paths.data),
        "problems": st.startup_problems,
        "engine": _engine_info(st.registry.get(None)),
    }


#: 종료 요청에 반드시 붙어야 하는 머리글. 다른 웹페이지가 브라우저를 통해 이 주소로
#: 몰래 종료를 요청하지 못하게 한다(사용자 지정 머리글은 교차 출처 요청에서 사전 확인을 거치고, 이 서버는 허용하지 않는다).
SHUTDOWN_HEADER = "x-voc-action"
SHUTDOWN_VALUE = "shutdown"
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]"}


def _host_only(value: str) -> str:
    value = (value or "").strip().lower()
    if value.startswith("["):
        return value.split("]", 1)[0] + "]"
    return value.split(":", 1)[0]


def _active_job_ids(request: Request) -> list[str]:
    runner = _state(request).runner
    with runner._lock:
        states = list(runner.jobs.items())
    return [jid for jid, s in states if s.status in ("queued", "running")]


@router.post("/shutdown")
def shutdown(request: Request, force: bool = False) -> dict:
    """프로그램(서버)을 끈다. 화면의 '프로그램 종료' 버튼이 부른다.

    - 사용자 지정 머리글이 없거나 Host·Origin 이 이 PC(127.0.0.1)가 아니면 거부한다.
    - 처리 중인 작업이 있으면 force 없이는 409 로 알린다. force 면 작업을 취소하고 끈다
      (중단된 작업은 다음 실행에서 이어서 할 수 있다).
    """
    if request.headers.get(SHUTDOWN_HEADER, "").lower() != SHUTDOWN_VALUE:
        raise HTTPException(403, "종료 요청 형식이 올바르지 않습니다")
    if _host_only(request.headers.get("host", "")) not in _LOCAL_HOSTS:
        raise HTTPException(403, "이 PC에서 보낸 요청만 받습니다")
    origin = request.headers.get("origin")
    if origin and _host_only(origin.split("://", 1)[-1]) not in _LOCAL_HOSTS:
        raise HTTPException(403, "이 PC에서 보낸 요청만 받습니다")

    st = _state(request)
    active = _active_job_ids(request)
    if active and not force:
        raise HTTPException(409, {"code": "E_JOBS_RUNNING", "message":
                                  f"처리 중인 작업이 {len(active)}개 있습니다. 지금 끄면 작업이 중단됩니다.",
                                  "active_jobs": len(active)})
    for jid in active:
        st.runner.cancel(jid)

    request_exit = getattr(st, "request_exit", None)
    logging_setup.event(log, "shutdown_requested", forced=bool(active))
    if request_exit is not None:
        # 응답이 나간 뒤에 끈다. 취소한 작업이 상태를 저장할 시간도 잠깐 준다.
        threading.Timer(0.8 if active else 0.3, request_exit).start()
    return {"stopping": request_exit is not None, "cancelled_jobs": len(active)}


def _engine_info(entry) -> dict:
    return {
        "name": entry.name,
        "loaded": entry.loaded,
        "load_ms": entry.load_ms,
        "error": entry.error or entry.load_error,
    }


@router.get("/engines")
def engines(request: Request) -> dict:
    st = _state(request)
    return {
        "active": st.registry.get(None).name,
        "engines": [e.to_dict() for e in st.registry.list()],
    }


# --------------------------------------------------------------------- #
# 1단계 — 열 판정 미리보기


@router.post("/plans")
async def create_plan(request: Request, files: list[UploadFile] = File(...)) -> dict:
    """파일을 올려 열 판정만 받는다. 아직 아무것도 처리하지 않는다."""
    st = _state(request)
    if not files:
        raise HTTPException(400, "파일이 없습니다")

    saved, rejected = await _save_uploads(st, files)
    if not saved:
        raise HTTPException(400, {"message": "처리할 수 있는 파일이 없습니다", "rejected": rejected})

    plan = st.plans.create(saved)
    return {**plan.to_dict(), "rejected": rejected}


@router.get("/plans/{plan_id}")
def get_plan(request: Request, plan_id: str) -> dict:
    plan = _state(request).plans.get(plan_id)
    if not plan:
        raise HTTPException(404, "판정 결과가 없습니다. 파일을 다시 올려 주세요.")
    return plan.to_dict()


# --------------------------------------------------------------------- #
# 2단계 — 실행


@router.post("/jobs")
async def create_job(
    request: Request,
    files: list[UploadFile] | None = File(None),
    plan_id: str = Form(""),
    engine: str = Form(""),
    mask_style: str = Form(masking.STYLE_TOKEN),
    overrides: str = Form("[]"),
    sheets: str = Form("{}"),
    column_actions: str | None = Form(None),
) -> dict:
    """plan_id 로 실행하거나, 파일을 바로 올려 실행한다.

    overrides: [{"file_idx":0,"sheet":"접수현황","col_key":"H","verdict":"freetext"}, …]
    sheets:    {"0": ["접수현황"]}  — 파일별로 처리할 시트
    """
    st = _state(request)
    if mask_style not in (masking.STYLE_TOKEN, masking.STYLE_BLOCK):
        raise HTTPException(400, f"알 수 없는 표기 방식: {mask_style}")

    # 엔진 사전 검사: 등록·적재 오류가 있으면 작업을 만들지 않는다. 더미로 폴백하지 않는다.
    entry = st.registry.get(engine or None)
    if entry.error or entry.load_error:
        raise HTTPException(409, {
            "code": E_ENGINE_LOAD,
            "message": f"모델을 불러오지 못했습니다({E_ENGINE_LOAD})",
            "engine": entry.name,
        })
    warning = DUMMY_WARNING if entry.name == regex_only.Engine.name else None

    rejected: list[dict] = []
    if plan_id:
        plan = st.plans.get(plan_id)
        if not plan:
            raise HTTPException(404, "판정 결과가 없습니다. 파일을 다시 올려 주세요.")
        saved = [(f.path, f.name) for f in plan.files]
        missing = [n for p, n in saved if not p.is_file()]
        if missing:
            raise HTTPException(410, f"올린 파일이 사라졌습니다: {', '.join(missing)}")
    elif files:
        saved, rejected = await _save_uploads(st, files)
        if not saved:
            raise HTTPException(400, {"message": "처리할 수 있는 파일이 없습니다", "rejected": rejected})
    else:
        raise HTTPException(400, "plan_id 또는 files가 필요합니다")

    try:
        raw_ov = json.loads(overrides or "[]")
        # 양식 단위로 받는다. 그 양식에 속한 모든 파일에 같은 결정이 적용된다.
        # {"group":"g1","col_key":"H","verdict":"skip"}
        groups = plan.groups if plan_id else []
        actions = None
        if column_actions is not None:
            if not plan_id: raise HTTPException(400, f'{BAD_OPTIONS}: 열 선택에는 파일 분석 결과가 필요합니다.')
            if raw_ov or json.loads(sheets or '{}'): raise HTTPException(400, f'{BAD_OPTIONS}: 새 열 선택값은 기존 overrides 또는 시트 제한과 함께 사용할 수 없습니다.')
            requested = json.loads(column_actions)
            try:
                actions = column_policy.resolve(groups, requested)
            except ValueError as exc:
                # column_policy 의 ValueError 는 모두 고정된 사용자 문구다(경로·파일명 없음)
                raise HTTPException(400, f'{BAD_OPTIONS}: {exc}') from None
            if not any(p['mode'] not in ('keep', 'exclude') for p in actions.values()): raise HTTPException(400, f'{BAD_OPTIONS}: 마스킹할 열을 하나 이상 선택해 주세요.')
        ov = grouping.override_map(groups, raw_ov)
        sh = {int(k): list(v) for k, v in json.loads(sheets or "{}").items()}
    except HTTPException:
        raise
    except Exception:
        # 예외 문자열에는 입력값·경로가 섞일 수 있으므로 응답에 넣지 않는다
        raise HTTPException(400, BAD_OPTIONS) from None

    bad = [v for v in ov.values() if v not in ("freetext", "skip")]
    if bad:
        raise HTTPException(400, f"verdict는 freetext 또는 skip이어야 합니다: {bad}")

    state = st.runner.create(
        saved, engine_name=engine, mask_style=mask_style, overrides=ov, sheets=sh, column_actions=actions
    )
    result = {"job": state.snapshot(), "rejected": rejected}
    if warning:
        result["warning"] = warning
    return result


@router.get("/jobs/{job_id}")
def job_status(request: Request, job_id: str) -> dict:
    state = _job_or_404(request, job_id)
    if state.status == 'done' and not state.legacy: _state(request).review.summary(job_id)
    return state.snapshot()

def _editable(request, job_id):
    state = _reviewable(request, job_id)
    if state.status != 'done': raise HTTPException(409, '정상 완료된 작업만 검토할 수 있습니다.')
    return state

@router.post('/jobs/{job_id}/review/cells/{cell_id}/confirm')
def confirm_review(request: Request, job_id: str, cell_id: int, revision: int = Form(...)):
    _editable(request, job_id)
    try:
        result = _state(request).review.acknowledge(job_id, cell_id, revision)
        with _state(request).session_factory() as session:
            session.add(models.Audit(job_id=job_id, action='review_confirmed', detail=f'셀 {cell_id} · 수정 버전 {revision}'))
            session.commit()
        return result
    except ValueError as exc: raise HTTPException(409, str(exc))
    except LookupError as exc: raise HTTPException(410, str(exc))

@router.post('/jobs/{job_id}/validate')
def validate_outputs(request: Request, job_id: str):
    _editable(request, job_id)
    try:
        result = _state(request).review.validate(job_id)
        with _state(request).session_factory() as session:
            session.add(models.Audit(job_id=job_id, action='validated', detail=f"수정 버전 {result['revision']} · {result['validation_status']} · 남은 검토 {result['remaining']}"))
            session.commit()
        return result
    except ValueError as exc: raise HTTPException(409, str(exc))
    except LookupError as exc: raise HTTPException(410, str(exc))


@router.get("/jobs/{job_id}/columns")
def job_columns(request: Request, job_id: str) -> dict:
    """열 판정 결과. 판정이 틀렸는지 담당자가 바로 본다."""
    st = _state(request)
    state = _job_or_404(request, job_id)
    rows = st.runner.column_rows(state)
    return {
        "processed": [c for c in rows if c["verdict"] == "freetext"],
        "skipped": [c for c in rows if c["verdict"] != "freetext"],
        "warnings": [c for c in rows if c.get("structured_pii")],
        "manual": [c for c in rows if c.get("manual")],
    }


@router.get("/jobs/{job_id}/review")
def job_review(request: Request, job_id: str, limit: int = 500) -> dict:
    """검수 권장 목록. 원문은 담지 않고 위치와 사유만 돌려준다."""
    state = _job_or_404(request, job_id)
    items = state.review_items
    by_reason: dict[str, int] = {}
    for it in items:
        by_reason[it["reason"] or "기타"] = by_reason.get(it["reason"] or "기타", 0) + 1
    return {
        "total": len(items),
        "by_reason": sorted(
            ({"reason": k, "count": v} for k, v in by_reason.items()),
            key=lambda x: -x["count"],
        ),
        "items": items[: min(limit, 5000)],
    }


@router.post("/jobs/{job_id}/cancel")
def job_cancel(request: Request, job_id: str) -> dict:
    if not _state(request).runner.cancel(job_id):
        raise HTTPException(409, "중단할 수 없는 상태입니다")
    return {"ok": True}


@router.post("/jobs/{job_id}/resume")
def job_resume(request: Request, job_id: str) -> dict:
    """중단·실패한 작업을 처리 안 된 칸부터 이어서 한다."""
    state = _reviewable(request, job_id)
    if not _state(request).runner.resume(job_id):
        raise HTTPException(
            409,
            "이어서 할 수 없는 상태입니다 "
            f"(상태: {state.status}, 남은 칸: {max(0, state.total_cells - state.done_cells)})",
        )
    return {"ok": True}


@router.get("/jobs/{job_id}/events")
async def job_events(request: Request, job_id: str):
    """진행률을 서버가 밀어준다 (SSE).

    1초 폴링으로도 되지만, 12분 작업에서 폴링은 요청이 700번 쌓이고
    창을 다시 열 때 진행률이 끊긴다. 프론트는 이 연결이 안 되면 폴링으로 돌아간다.
    """
    _job_or_404(request, job_id)
    runner = _state(request).runner

    async def stream():
        last = ""
        idle = 0
        while True:
            if await request.is_disconnected():
                return
            state = runner.get(job_id)
            if state is None:
                yield "event: gone\ndata: {}\n\n"
                return
            snap = json.dumps(state.snapshot(), ensure_ascii=False)
            if snap != last:
                last = snap
                idle = 0
                yield f"data: {snap}\n\n"
            else:
                idle += 1
                if idle % 15 == 0:
                    yield ": keep-alive\n\n"   # 중간 프록시가 끊지 않게
            if state.status in ("done", "failed", "cancelled"):
                yield "event: end\ndata: {}\n\n"
                return
            await asyncio.sleep(0.7)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# --------------------------------------------------------------------- #
# 검수 (M3)
#
# 아래 응답 일부에는 원문(개인정보)이 들어 있다. 비교 화면을 만들려면 필요하고,
# 서버는 127.0.0.1 에만 바인딩하므로 이 컴퓨터 밖으로 나가지 않는다.


class GridEdit(BaseModel):
    file: int = Field(ge=0)
    sheet: str
    row: int = Field(ge=1)
    col: int = Field(ge=1)
    revision: str
    start: int | None = None
    end: int | None = None
    type: str = "name"
    acknowledge: bool = False
    undo: int | None = None
    span_id: int | None = None
    span_action: str | None = None


@router.get("/jobs/{job_id}/review/grid")
def review_grid(request: Request, job_id: str, file: int = 0, sheet: str | None = None):
    _reviewable(request, job_id)
    try:
        return _state(request).review.grid(job_id, file, sheet)
    except (ValueError, LookupError) as exc:
        raise HTTPException(409, str(exc))


@router.post("/jobs/{job_id}/review/grid/edit")
def review_grid_edit(request: Request, job_id: str, edit: GridEdit):
    _reviewable(request, job_id)
    try:
        result = _state(request).review.grid_edit(job_id, edit.file, edit.sheet, edit.row, edit.col,
            edit.revision, start=edit.start, end=edit.end, typ=edit.type,
            acknowledge=edit.acknowledge, undo=edit.undo, span_id=edit.span_id, span_action=edit.span_action)
    except (ValueError, LookupError) as exc:
        raise HTTPException(409, str(exc))
    # 검수 활동은 보관 기한을 늘린다(last_activity_at)
    _state(request).runner.touch(job_id)
    return result


@router.post("/jobs/{job_id}/review/validate")
def review_validate(request: Request, job_id: str):
    _reviewable(request, job_id)
    try:
        result = _state(request).review.validate_grid(job_id, rebuild=True)
    except (ValueError, LookupError) as exc:
        raise HTTPException(409, str(exc))
    except (OSError, zipfile.BadZipFile):
        # 예외 문자열에는 산출물 경로(원래 파일명)가 섞일 수 있으므로 코드 문구만 보낸다
        raise HTTPException(409, f'결과 엑셀 생성·검증에 실패했습니다. 파일 잠금, 저장 권한 또는 파일 손상을 확인해 주세요. '
                                 f'{errors.message(errors.E_WRITE)}') from None
    _state(request).runner.touch(job_id)
    return result


@router.get('/jobs/{job_id}/review/grid/original')
def grid_original(request: Request, job_id: str, file: int, sheet: str, row: int, col: int):
    _reviewable(request, job_id)
    try:
        return _state(request).review.grid_original(job_id, file, sheet, row, col)
    except (ValueError, LookupError) as exc:
        raise HTTPException(409, str(exc))


@router.get('/jobs/{job_id}/review/grid/originals')
def grid_originals(request: Request, job_id: str, file: int, sheet: str):
    """원문 나란히 보기용. 시트의 모든 칸 원문을 돌려준다(127.0.0.1 밖으로 나가지 않는다)."""
    _reviewable(request, job_id)
    try:
        return _state(request).review.grid_originals(job_id, file, sheet)
    except (ValueError, LookupError) as exc:
        raise HTTPException(409, str(exc))


@router.get("/pii-types")
def pii_types() -> dict:
    """검수에서 유형을 고를 때 쓰는 목록."""
    return {
        "types": [
            {"code": t, "label": PII_LABELS.get(t, t), "severity": SEVERITY.get(t, "low")}
            for t in USER_TYPES
        ]
    }


@router.get("/jobs/{job_id}/review/summary")
def review_summary(request: Request, job_id: str) -> dict:
    _reviewable(request, job_id)
    got = _state(request).review.summary(job_id)
    if got is None:
        raise HTTPException(410, "작업 데이터가 없습니다 (이미 파기되었을 수 있습니다)")
    return got


@router.get("/jobs/{job_id}/review/rows")
def review_rows(
    request: Request, job_id: str, file: int | None = None,
    sheet: str = "", columns: str = "", priority: bool = False,
    limit: int = 100, offset: int = 0,
) -> dict:
    """검토 대상 열을 같은 파일·시트·행 단위로 묶어 조회한다."""
    _reviewable(request, job_id)
    selected = [c.strip() for c in columns.split(",") if c.strip()]
    rows = _state(request).review.list_rows(
        job_id, file_idx=file, sheet=sheet or None,
        columns=selected or None, must_review=priority,
        limit=min(max(limit, 1), 200),
        offset=max(0, offset),
    )
    if rows is None:
        raise HTTPException(410, "작업 데이터가 없습니다")
    return {
        "items": rows, "file": file, "sheet": sheet, "priority": priority,
        "columns": selected, "limit": min(max(limit, 1), 200),
        "offset": max(0, offset),
    }


@router.get("/jobs/{job_id}/review/cells/{cell_id}")
def review_detail(
    request: Request, job_id: str, cell_id: int,
    flag: str = "flagged", file: int | None = None,
) -> dict:
    _reviewable(request, job_id)
    got = _state(request).review.detail(
        job_id, cell_id, flag=flag or None, file_idx=file,
    )
    if got is None:
        raise HTTPException(404, "해당 칸이 없습니다")
    return got


@router.post("/jobs/{job_id}/review/cells/{cell_id}/spans")
def review_add_span(
    request: Request, job_id: str, cell_id: int,
    start: int = Form(...), end: int = Form(...), type: str = Form(...),
) -> dict:
    _editable(request, job_id)
    try:
        return _state(request).review.add_span(job_id, cell_id, start, end, type)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except LookupError as exc:
        raise HTTPException(410, str(exc))


@router.delete("/jobs/{job_id}/review/spans/{span_id}")
def review_release_span(request: Request, job_id: str, span_id: int) -> dict:
    _editable(request, job_id)
    try:
        return _state(request).review.release_span(job_id, span_id)
    except LookupError as exc:
        raise HTTPException(410, str(exc))


@router.post("/jobs/{job_id}/review/spans/{span_id}/restore")
def review_restore_span(request: Request, job_id: str, span_id: int) -> dict:
    _editable(request, job_id)
    try:
        return _state(request).review.restore_span(job_id, span_id)
    except LookupError as exc:
        raise HTTPException(410, str(exc))


@router.post("/jobs/{job_id}/review/spans/{span_id}/type")
def review_retype_span(
    request: Request, job_id: str, span_id: int, type: str = Form(...)
) -> dict:
    _editable(request, job_id)
    try:
        return _state(request).review.retype_span(job_id, span_id, type)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except LookupError as exc:
        raise HTTPException(410, str(exc))


@router.post("/jobs/{job_id}/rebuild")
def rebuild_outputs(request: Request, job_id: str) -> dict:
    """검수 수정을 반영해 엑셀·통합본을 다시 만든다."""
    st = _state(request)
    state = _reviewable(request, job_id)
    if state.status != 'done':
        raise HTTPException(409, "처리가 끝난 뒤에 다시 만들 수 있습니다")
    try:
        result = st.review.rebuild(job_id)
    except LookupError as exc:
        raise HTTPException(410, str(exc))
    except (OSError, ValueError):
        raise HTTPException(500, '결과 파일을 다시 만들지 못했습니다. 다운로드는 제한됩니다. 저장 공간과 파일 사용 여부를 확인해 주세요.') from None
    with st.session_factory() as s:
        job = s.get(models.Job, job_id)
        if job:
            job.last_activity_at = datetime.now(timezone.utc)
            job.span_count = result["span_count"]
            job.edit_count = result["edits"]
            job.flagged_count = result["review_count"]
        s.add(models.Audit(
            job_id=job_id, action="rebuilt",
            detail=f"수정 {result['edits']}건 반영 · 파일 {len(result['files'])}개",
        ))
        s.commit()
    return {"ok": True, **result, "job": state.snapshot()}


# --------------------------------------------------------------------- #
# 다운로드

def _download_guard(request, job_id):
    try: _state(request).review.download_guard(job_id)
    except ValueError as exc: raise HTTPException(403, str(exc))
    except LookupError as exc: raise HTTPException(410, str(exc))
    # 활동 시각을 남긴다. 첫 다운로드 시각은 개별·zip·통합본 응답을 만든 뒤에 남긴다(보관 정책 기준)
    _state(request).runner.touch(job_id)


PREVIEW_ROWS = 1000  # 한 시트가 보통 수백 행이라 전체를 보여준다. 그보다 크면 앞부분만
PREVIEW_COLS = 30
PREVIEW_CELL_CHARS = 2000


def _preview_workbook(path, rows: int) -> dict:
    """산출 엑셀의 앞부분을 보여준다. 다운로드될 파일을 그대로 읽는다(개인정보는 이미 가려진 결과)."""
    from openpyxl import load_workbook
    rows = max(1, min(int(rows), 2000))
    wb = load_workbook(path, read_only=True, data_only=False)
    try:
        sheets = []
        for ws in wb.worksheets:
            body = []
            for r in ws.iter_rows(min_row=1, max_row=rows, max_col=PREVIEW_COLS, values_only=True):
                body.append(["" if v is None else str(v)[:PREVIEW_CELL_CHARS] for v in r])
            # 서식만 남은 빈 열은 보여주지 않는다(시트 크기 정보가 실제보다 넓을 수 있다)
            width = max((i + 1 for r in body for i, v in enumerate(r) if v != ""), default=1)
            body = [r[:width] for r in body]
            total_cols = width if width < PREVIEW_COLS else (ws.max_column or width)
            sheets.append({"name": ws.title, "rows": body, "total_rows": ws.max_row or len(body),
                           "total_cols": total_cols, "cols_shown": width})
        return {"sheets": sheets, "rows_limit": rows}
    finally:
        wb.close()


@router.get("/jobs/{job_id}/preview/file/{idx}")
def preview_one(request: Request, job_id: str, idx: int, rows: int = PREVIEW_ROWS):
    """다운로드될 개별 엑셀 미리보기. 다운로드와 같은 검증을 통과해야 하고, 다운로드로 세지 않는다."""
    state = _reviewable(request, job_id)
    with state.workflow_lock:
        _download_guard(request, job_id)
        for slot in state.files:
            if slot.idx == idx and slot.out_path and slot.out_path.is_file():
                return _preview_workbook(slot.out_path, rows)
    raise HTTPException(404, "결과 파일이 없습니다")


@router.get("/jobs/{job_id}/preview/combined")
def preview_combined(request: Request, job_id: str, rows: int = PREVIEW_ROWS):
    state = _reviewable(request, job_id)
    with state.workflow_lock:
        _download_guard(request, job_id)
        if not state.combined_path or not state.combined_path.is_file():
            raise HTTPException(404, "통합 파일이 없습니다")
        return _preview_workbook(state.combined_path, rows)


@router.get("/jobs/{job_id}/download/file/{idx}")
def download_one(request: Request, job_id: str, idx: int):
    state = _reviewable(request, job_id)
    with state.workflow_lock:
        _download_guard(request, job_id)
        for slot in state.files:
            if slot.idx == idx and slot.out_path and slot.out_path.is_file():
                response = Response(slot.out_path.read_bytes(), media_type=XLSX_MIME,
                                    headers={"Content-Disposition": _attachment(slot.out_path.name), "Cache-Control": "no-store"})
                # 산출 파일이 1개이면 화면에 zip 버튼이 없다. 개별 다운로드도 첫 다운로드로 센다
                _state(request).runner.touch(job_id, downloaded=True)
                return response
    raise HTTPException(404, "결과 파일이 없습니다")


@router.get("/jobs/{job_id}/download/combined")
def download_combined(request: Request, job_id: str):
    state = _reviewable(request, job_id)
    with state.workflow_lock:
        _download_guard(request, job_id)
        if not state.combined_path or not state.combined_path.is_file():
            raise HTTPException(404, "통합 파일이 없습니다 (파일이 1개이면 만들지 않습니다)")
        response = Response(state.combined_path.read_bytes(), media_type=XLSX_MIME,
                            headers={"Content-Disposition": _attachment(state.combined_path.name), "Cache-Control": "no-store"})
        _state(request).runner.touch(job_id, downloaded=True)
        return response


@router.get("/jobs/{job_id}/download")
def download_zip(request: Request, job_id: str):
    state = _reviewable(request, job_id)
    with state.workflow_lock:
        _download_guard(request, job_id)
        items = [s.out_path for s in state.files if s.out_path and s.out_path.is_file()]
        if state.combined_path and state.combined_path.is_file():
            items.append(state.combined_path)
        if not items:
            raise HTTPException(404, "결과 파일이 없습니다")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for p in items:
                zf.write(p, arcname=p.name)
        _state(request).runner.touch(job_id, downloaded=True)
    buf.seek(0)
    return StreamingResponse(
        buf, media_type="application/zip",
        headers={"Content-Disposition": _attachment(f"{job_id}_마스킹.zip"), "Cache-Control": "no-store"},
    )


def _attachment(filename: str) -> str:
    """HTTP 헤더는 latin-1 만 담을 수 있다. 한글 파일명은 RFC 5987 로 적는다.

    그냥 f-string 으로 넣으면 UnicodeEncodeError 로 500 이 난다.
    """
    ascii_fallback = filename.encode("ascii", "replace").decode("ascii").replace("?", "_")
    quoted = quote(filename, safe="")
    return f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quoted}"


# --------------------------------------------------------------------- #
# 이력과 파기


@router.get("/jobs")
def job_history(request: Request, limit: int = 30) -> dict:
    """영구 DB의 처리 이력. 개인정보는 들어 있지 않다."""
    st = _state(request)
    with st.session_factory() as s:
        rows = (
            s.query(models.Job)
            .order_by(models.Job.created_at.desc())
            .limit(min(limit, 200))
            .all()
        )
        # 목록은 app.db 와 파일 존재 여부만 본다. 작업 DB 를 열지 않는다.
        return {
            "jobs": [
                {
                    "id": j.id,
                    "created_at": j.created_at.isoformat() if j.created_at else None,
                    "status": j.status,
                    "engine": j.engine_name,
                    "files": j.file_count,
                    "cells": j.cell_count,
                    "spans": j.span_count,
                    "flagged": j.flagged_count,
                    "skipped": j.skipped_count,
                    "elapsed_ms": j.elapsed_ms,
                    "purged": j.purged_at is not None or j.purge_state == "purged",
                    "phase": j.phase,
                    "total_cells": j.total_cells,
                    "done_cells": j.done_cells,
                    "resumable": bool(j.resumable),
                    "legacy": bool(j.legacy),
                    "purge_state": j.purge_state,
                    "has_data": is_job_id(j.id) and (st.paths.work / f"{j.id}.db").exists(),
                }
                for j in rows
            ]
        }


RETENTION_WARNING = "보관 정책이 '삭제 안 함'입니다. 개인정보가 든 작업 데이터가 이 PC에 계속 남습니다."


def _retention_ctx(st) -> dict:
    return {"paths": st.paths, "session_factory": st.session_factory,
            "runner": st.runner, "plans": getattr(st, "plans", None)}


@router.get("/data")
def retained_data(request: Request) -> dict:
    """개인정보가 남아 있는 작업 목록. 담당자가 직접 확인하고 지울 수 있게."""
    st = _state(request)
    items = retention.list_retained(st.paths)
    policy = retention.get_policy(st.session_factory)
    # 목록은 app.db 와 파일 존재 여부만 본다. 작업 DB 를 열지 않는다.
    rows = {}
    with st.session_factory() as s:
        if items:
            for j in s.query(models.Job).filter(models.Job.id.in_([i.job_id for i in items])):
                rows[j.id] = (j.status, bool(j.legacy), j.purge_state)
        failed = s.query(models.Job).filter(models.Job.purge_state == "pending").count()
    result = {
        "policy": policy,
        "policies": list(retention.POLICIES),
        "retain_days": int(policy) if policy.isdigit() else None,
        "purge_failed": failed,
        "total_bytes": sum(i.bytes for i in items),
        "items": [
            {**i.to_dict(), "status": rows.get(i.job_id, (None, True, None))[0],
             "legacy": rows.get(i.job_id, (None, True, None))[1],
             "purge_state": rows.get(i.job_id, (None, True, None))[2]}
            for i in items
        ],
    }
    if policy == "never":
        result["warning"] = RETENTION_WARNING
    return result


class RetentionPolicy(BaseModel):
    policy: str


@router.get("/settings/retention")
def get_retention(request: Request) -> dict:
    policy = retention.get_policy(_state(request).session_factory)
    return {"policy": policy, "policies": list(retention.POLICIES),
            "warning": RETENTION_WARNING if policy == "never" else None}


@router.put("/settings/retention")
def put_retention(request: Request, body: RetentionPolicy) -> dict:
    """보관 정책을 바꾸고 곧바로 한 번 정리한다."""
    st = _state(request)
    try:
        policy = retention.set_policy(st.session_factory, body.policy)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    # 이전 정책에서 만료로 본 작업의 음성 캐시를 지운다(새 정책으로 다시 판정)
    st.runner.clear_missing()
    swept = retention.sweep_once(retention.utcnow, **_retention_ctx(st))
    return {"policy": policy, "warning": RETENTION_WARNING if policy == "never" else None,
            "sweep": {"purged": len(swept["purged"]), "pending": len(swept["pending"]),
                      "busy": len(swept["busy"]), "uploads": swept["uploads"]}}


@router.delete("/jobs/{job_id}/data")
def purge_job(request: Request, job_id: str) -> dict:
    """한 작업의 개인정보를 지운다. 처리 기록은 남는다.

    workflow_lock 을 여기서 잡지 않는다. 잠금은 purge_job_safely 가 정해진 순서로 잡는다.
    """
    st = _state(request)
    got = retention.purge_job_safely(job_id, "user", retention.utcnow, **_retention_ctx(st))
    if got.outcome == "active":
        raise HTTPException(409, "처리 중인 작업은 먼저 중단해 주세요.")
    if got.outcome == "busy":
        raise HTTPException(409, "작업을 사용 중입니다. 잠시 후 다시 시도해 주세요.")
    if got.outcome == "pending":
        raise HTTPException(409, {"code": retention.E_PURGE_PARTIAL,
                                  "message": "일부 파일을 지우지 못했습니다. 다음 정리 때 다시 시도합니다."})
    return {"ok": True, "removed": got.removed}


@router.delete("/data")
def purge_everything(request: Request) -> dict:
    """보관 중인 작업 데이터를 전부 지운다. 처리 중·사용 중인 작업은 건드리지 않는다."""
    st = _state(request)
    ctx = _retention_ctx(st)
    ids = {i.job_id for i in retention.list_retained(st.paths)}
    with st.session_factory() as s:
        ids |= {jid for (jid,) in s.query(models.Job.id).filter(models.Job.purge_state == "pending")}
    jobs, files, kept, failed = [], 0, [], []
    for job_id in sorted(i for i in ids if is_job_id(i)):
        got = retention.purge_job_safely(job_id, "user", retention.utcnow, **ctx)
        if got.outcome in ("active", "busy"):
            kept.append(job_id)
        elif got.outcome == "pending":
            failed.append(job_id)
        elif got.removed:
            jobs.append(job_id)
            files += len(got.removed)
    return {"ok": True, "jobs": jobs, "files": files, "kept_running": kept, "failed": failed}
