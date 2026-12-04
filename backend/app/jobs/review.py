"""검수 — 사람이 모델 결과를 고치는 단계.

모델은 95%를 찾는다. 나머지를 사람이 메우지 못하면 95%로 끝난다.
그래서 이 단계가 시스템에서 가장 중요하다.

원칙
 - 해제한 span 을 지우지 않는다. state 만 바꿔 '모델이 잘못 찾은 것' 기록을 남긴다
 - 사람이 추가한 span 은 origin='user' 로 구분한다. 다음 학습 데이터가 된다
 - 수정은 최종 엑셀·통합본에 반영된다 (반영하지 않으면 고치는 의미가 없다)
"""
from __future__ import annotations

import logging
from functools import wraps
from pathlib import Path

from ..core import combine, excel_io, masking, verify
from ..engines.base import PII_LABELS, SEVERITY, USER_TYPES, Span
from ..store.work_db import WorkDB
from . import safety
from .ids import inside, validate_job_id
from .spreadsheet import SpreadsheetReview

LEGACY_MESSAGE = '이전 버전 작업: 삭제만 가능'
#: 작업 DB 를 바꾸는 검수 조작. 끝나면 작업 상태와 활동 시각을 기록한다
MUTATING = {'add_span', 'release_span', 'restore_span', 'retype_span', 'rebuild', 'acknowledge', 'validate'}


def synchronized(fn):
    @wraps(fn)
    def call(self, job_id, *args, **kwargs):
        state = self.runner.get(job_id)
        if not state:
            raise LookupError('작업을 찾을 수 없습니다.')
        with state.workflow_lock:
            if state.legacy:
                raise ValueError(LEGACY_MESSAGE)
            if fn.__name__ in MUTATING and state.status != 'done':
                raise ValueError('정상 완료된 작업만 검토하거나 검증할 수 있습니다.')
            result = fn(self, job_id, *args, **kwargs)
            if fn.__name__ in MUTATING:
                self.runner.persist(state)
            return result
    return call

log = logging.getLogger(__name__)


class ReviewService(SpreadsheetReview):
    """작업 DB 를 열어 검수 조작을 처리한다.

    작업이 끝난 뒤라 쓰기 주체가 사람 하나뿐이고, SQLite 를 요청마다 열고 닫는다.
    연결을 들고 있으면 파기(파일 삭제)가 막힌다.
    """

    def __init__(self, paths, runner) -> None:
        self.paths = paths
        self.runner = runner

    # -- 열기 ---------------------------------------------------------- #

    def db_path(self, job_id: str) -> Path:
        return inside(self.paths.work, f"{validate_job_id(job_id)}.db")

    def open(self, job_id: str) -> WorkDB | None:
        # 확인 후 열기(TOCTOU) 대신 있는 파일만 연다. 지워졌으면 빈 DB 를 만들지 않는다.
        return WorkDB.open_existing(self.db_path(job_id))

    def _grid_state(self, job_id):
        state = super()._grid_state(job_id)
        if state.legacy:
            raise ValueError(LEGACY_MESSAGE)
        return state

    def grid_edit(self, job_id, *args, **kwargs):
        result = super().grid_edit(job_id, *args, **kwargs)
        self.runner.touch(job_id)
        return result

    def validate_grid(self, job_id, *, rebuild=False):
        result = super().validate_grid(job_id, rebuild=rebuild)
        self.runner.touch(job_id)
        return result

    # -- 조회 ---------------------------------------------------------- #

    @synchronized
    def summary(self, job_id: str) -> dict | None:
        db = self.open(job_id)
        if not db:
            return None
        try:
            s = db.review_summary()
            names = self._file_names(job_id)
            s["files"] = [
                {**f, "file": names.get(f["file_idx"], "?")}
                for f in db.review_file_counts()
            ]
            s["layout"] = [
                {
                    **layout,
                    "file": names.get(layout["file_idx"], "?"),
                }
                for layout in db.review_layout()
            ]
            s["edits"] = db.edit_count()
            state = self.runner.get(job_id)
            s['workflow'] = safety.workflow(state, db)
            state.workflow = s['workflow']
            priority = db.priority_file_counts()
            s['layout'].sort(key=lambda f: -priority.get(f['file_idx'], 0))
            return s
        finally:
            db.close()

    @synchronized
    def list_rows(
        self, job_id: str, *, file_idx: int | None = None,
        sheet: str | None = None, columns: list[str] | None = None,
        must_review: bool = False,
        limit: int = 100, offset: int = 0,
    ) -> list[dict] | None:
        """검수 대상 열을 같은 행 단위로 묶어 반환한다."""
        db = self.open(job_id)
        if not db:
            return None
        try:
            rows = db.list_review_rows(
                file_idx=file_idx, sheet=sheet, columns=columns,
                must_review=must_review,
                limit=limit, offset=offset,
            )
            names = self._file_names(job_id)
            for row in rows:
                row["file"] = names.get(row["file_idx"], "?")
                for cell in row["cells"]:
                    cell["flag_labels"] = [FLAG_LABELS.get(f, f) for f in cell["flags"]]
                    cell['reviewed'] = db.acknowledged(cell['id'])
            return rows
        finally:
            db.close()

    @synchronized
    def detail(
        self, job_id: str, cell_id: int, *,
        flag: str | None = None, file_idx: int | None = None,
    ) -> dict | None:
        """원문과 하이라이트 조각. 이 응답에는 개인정보가 들어 있다.

        127.0.0.1 에만 바인딩하므로 이 컴퓨터 밖으로 나가지 않는다.
        비교 화면을 만들려면 원문이 필요하고, 다른 방법이 없다.
        """
        db = self.open(job_id)
        if not db:
            return None
        try:
            d = db.cell_detail(cell_id)
            if not d:
                return None
            state = self.runner.get(job_id)
            style = state.mask_style if state else masking.STYLE_TOKEN
            text = d["text"]
            active = [
                Span(s["start"], s["end"], s["type"], s["score"])
                for s in d["spans"] if s["state"] == "active"
            ]
            result = masking.apply_spans(text, active, style=style)
            v = verify.verify_cell(
                text, result.text, span_count=len(active),
                damage_ratio=result.damage_ratio,
                span_scores=[(s.type, s.score) for s in active],
                review_below=safety.review_below_of(db),
            )
            from ..store.work_db import CellRow
            cell = CellRow(d['id'], d['file_idx'], d['sheet'], d['row_no'], d['col_index'], d['col_key'], text)
            result, flags, reason, required, hard = safety.check_cell(state, db, cell)
            v.flags, v.reason = flags, reason
            names = self._file_names(job_id)
            return {
                "cell_id": d["id"],
                'reviewed': db.acknowledged(cell_id),
                'review_required': required,
                'blocked': hard,
                'revision': db.edit_count(),
                'mode': safety.policy_for(state, cell).get('mode'),
                'detection_status': d.get('detection_status', 'unknown'),
                "file": names.get(d["file_idx"], "?"),
                "sheet": d["sheet"],
                "row": d["row_no"],
                "col_key": d["col_key"],
                "original": text,
                "masked": result.text,
                "damage_ratio": round(result.damage_ratio, 4),
                # 원문을 일반 구간과 개인정보 구간으로 쪼갠 조각. 화면이 이걸 그린다
                "pieces": self._pieces(text, d["spans"]),
                "spans": [
                    {
                        **s,
                        "value": text[s["start"]:s["end"]],
                        "label": PII_LABELS.get(s["type"], s["type"]),
                        "severity": SEVERITY.get(s["type"], "low"),
                    }
                    for s in d["spans"]
                ],
                "edits": d["edits"],
                "flags": v.flags,
                "flag_labels": [FLAG_LABELS.get(f, f) for f in v.flags],
                "reason": v.reason,
                "residual": [
                    {"type": t, "label": PII_LABELS.get(t, t), "value": val}
                    for t, val in v.residual
                ],
                **db.neighbor_cells(cell_id, file_idx=file_idx),
            }
        finally:
            db.close()

    # -- 수정 ---------------------------------------------------------- #

    @synchronized
    def add_span(self, job_id: str, cell_id: int, start: int, end: int, typ: str) -> dict:
        if typ not in USER_TYPES:
            raise ValueError(f"알 수 없는 유형입니다: {typ}")
        db = self.open(job_id)
        if not db:
            raise LookupError("작업 데이터가 없습니다 (이미 파기되었을 수 있습니다)")
        try:
            cell = db.cell_detail(cell_id)
            if not cell:
                raise LookupError("해당 칸이 없습니다")
            n = len(cell["text"])
            # 좌표를 조용히 당기지 않는다. 화면이 좌표를 잘못 보냈을 때
            # 엉뚱한 글자가 가려지고 아무도 알아채지 못한다.
            if start < 0 or end > n or end <= start:
                raise ValueError(
                    f"선택 범위가 잘못됐습니다 (start={start}, end={end}, 글자 수 {n})"
                )
            for s in cell["spans"]:
                if s["state"] == "active" and start < s["end"] and s["start"] < end:
                    raise ValueError(
                        f"이미 가려진 부분과 겹칩니다 ({PII_LABELS.get(s['type'], s['type'])})"
                    )
            span_id = db.add_user_span(cell_id, start, end, typ)
            return {"span_id": span_id, "value": cell["text"][start:end]}
        finally:
            db.close()

    @synchronized
    def release_span(self, job_id: str, span_id: int) -> dict:
        return self._set_state(job_id, span_id, "released")

    @synchronized
    def restore_span(self, job_id: str, span_id: int) -> dict:
        return self._set_state(job_id, span_id, "active")

    @synchronized
    def retype_span(self, job_id: str, span_id: int, typ: str) -> dict:
        if typ not in USER_TYPES:
            raise ValueError(f"알 수 없는 유형입니다: {typ}")
        db = self.open(job_id)
        if not db:
            raise LookupError("작업 데이터가 없습니다")
        try:
            cell_id = db.set_span_type(span_id, typ)
            if cell_id is None:
                raise LookupError("해당 항목이 없습니다")
            return {"cell_id": cell_id, "type": typ}
        finally:
            db.close()

    # -- 재생성 --------------------------------------------------------- #

    @synchronized
    def rebuild(self, job_id: str) -> dict:
        """검수 수정을 반영해 산출물을 다시 만든다.

        수정이 최종 엑셀에 반영되지 않으면 검수 화면이 아무 의미가 없다.
        """
        state = self.runner.get(job_id)
        if not state:
            raise LookupError("작업을 찾을 수 없습니다")
        db = self.open(job_id)
        if not db:
            raise LookupError("작업 데이터가 없습니다 (이미 파기되었을 수 있습니다)")

        try:
            db.set_meta('validation', {})
            out_dir = self.paths.outputs / job_id
            out_dir.mkdir(parents=True, exist_ok=True)

            by_file: dict[int, dict[tuple[str, int, int], str]] = {}
            total_chars = masked_chars = span_count = 0
            review_items: list[dict] = []
            names = self._file_names(job_id)

            for cell in db.iter_cells():
                spans = db.active_spans(cell.id)
                r = masking.apply_spans(cell.text, spans, style=state.mask_style)
                by_file.setdefault(cell.file_idx, {})[
                    (cell.sheet, cell.row_no, cell.col_index)
                ] = r.text
                total_chars += len(cell.text)
                masked_chars += r.masked_chars
                span_count += len(spans)
                r, flags, reason, required, hard = safety.check_cell(state, db, cell)
                db.update_review(cell.id, flags, reason, r.damage_ratio, required)
                if flags:
                    review_items.append({
                        "file": names.get(cell.file_idx, "?"), "sheet": cell.sheet,
                        "row": cell.row_no, "col_key": cell.col_key,
                        "reason": reason, "flags": flags,
                        "damage_ratio": round(r.damage_ratio, 4), "span_count": len(spans),
                    })

            written = []
            for slot in state.files:
                if slot.status == "skipped":
                    continue
                dst = out_dir / f"{slot.idx}_{Path(slot.name).stem}_마스킹_r{db.edit_count()}.xlsx"
                excel_io.write_masked(slot.path, dst, by_file.get(slot.idx, {}))
                slot.out_path = dst
                written.append(dst.name)

            state.span_count = span_count
            state.total_chars = total_chars
            state.masked_chars = masked_chars
            state.review_items = review_items

            state.combined_path = None
            done = [(s.out_path, s.name) for s in state.files if s.out_path]
            if len(done) > 1:
                try:
                    dst = out_dir / f"{job_id}_통합_마스킹_r{db.edit_count()}.xlsx"
                    info = combine.combine(done, dst, skip_sheets=safety.excluded_sheets(state))
                    state.combined_path = dst
                    state.combined_note = f"{info['note']} 총 {info['rows']:,}행"
                except Exception as exc:
                    log.warning("통합 재생성 실패: %s", exc)

            edits = db.edit_count()
            db.set_meta('output_revision', edits)
            state.workflow = safety.workflow(state, db)

            return {
                "files": written,
                "span_count": span_count,
                "edits": edits,
                "review_count": len(review_items),
                "damage_ratio": round(masked_chars / max(1, total_chars), 4),
            }
        finally:
            db.close()

    @synchronized
    def acknowledge(self, job_id, cell_id, revision):
        db = self.open(job_id)
        if not db: raise LookupError('작업 데이터가 없습니다.')
        try:
            if revision != db.edit_count(): raise ValueError('검토 내용이 변경되었습니다. 최신 내용을 다시 확인해 주세요.')
            cell = next((c for c in db.iter_cells() if c.id == cell_id), None)
            if not cell: raise LookupError('검토 항목이 없습니다.')
            if safety.check_cell(self.runner.get(job_id), db, cell)[4]:
                raise ValueError('해결되지 않은 개인정보 위험이 있습니다. 마스킹을 수정해 주세요.')
            db.acknowledge(cell_id, revision)
            return safety.workflow(self.runner.get(job_id), db)
        finally: db.close()

    @synchronized
    def validate(self, job_id):
        db = self.open(job_id)
        if not db: raise LookupError('작업 데이터가 없습니다.')
        state = self.runner.get(job_id)
        try:
            db.set_meta('validation', {})
            if state.legacy_reason:
                raise ValueError(f'업로드 원본을 확인할 수 없어 검증할 수 없습니다 ({state.legacy_reason}). 원본을 다시 업로드해 주세요.')
            state.workflow = safety.validate(state, db)
            return state.workflow
        finally: db.close()

    @synchronized
    def download_guard(self, job_id):
        db = self.open(job_id)
        if not db: raise LookupError('작업 데이터가 없습니다.')
        try: safety.require_download(self.runner.get(job_id), db)
        finally: db.close()

    # -- 내부 ---------------------------------------------------------- #

    def _set_state(self, job_id: str, span_id: int, state: str) -> dict:
        db = self.open(job_id)
        if not db:
            raise LookupError("작업 데이터가 없습니다")
        try:
            got = db.set_span_state(span_id, state)
            if not got:
                raise LookupError("해당 항목이 없습니다")
            return got
        finally:
            db.close()

    def _file_names(self, job_id: str) -> dict[int, str]:
        state = self.runner.get(job_id)
        return {f.idx: f.name for f in state.files} if state else {}

    @staticmethod
    def _pieces(text: str, spans: list[dict]) -> list[dict]:
        """원문을 조각으로 쪼갠다. 각 조각이 원문에서 어디서 시작하는지 들고 간다.

        화면에서 드래그로 범위를 고를 때, 선택한 지점의 원문 좌표를 알아내려면
        조각마다 시작 위치가 필요하다.
        """
        active = sorted(
            (s for s in spans if s["state"] == "active"), key=lambda s: s["start"]
        )
        out: list[dict] = []
        cursor = 0
        for s in active:
            if s["start"] > cursor:
                out.append({"kind": "text", "start": cursor, "text": text[cursor:s["start"]]})
            out.append({
                "kind": "span",
                "start": s["start"],
                "end": s["end"],
                "text": text[s["start"]:s["end"]],
                "span_id": s["id"],
                "type": s["type"],
                "label": PII_LABELS.get(s["type"], s["type"]),
                "severity": SEVERITY.get(s["type"], "low"),
                "score": s["score"],
                "origin": s["origin"],
            })
            cursor = s["end"]
        if cursor < len(text):
            out.append({"kind": "text", "start": cursor, "text": text[cursor:]})
        return out


FLAG_LABELS = {
    'full_mask_missing': '전체 마스킹 범위 확인 필요',
    'excluded_pii': '유지한 정형 개인정보 열',
    'kept_detection': '유지한 값에서 개인정보 탐지',
    'kept_soft_detection': '유지한 값에 개인정보 의심 형태(참고)',
    verify.FLAG_RESIDUAL: "가려야 할 형태가 남음",
    verify.FLAG_EMPTY: "탐지 0건",
    verify.FLAG_OVER: "과다 마스킹 의심",
    verify.FLAG_LOW_SCORE: "확신도 낮음",
    verify.FLAG_SPLIT: "쪼개 쓴 숫자 의심",
}
