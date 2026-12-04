"""Full workbook review. Only masked text and opaque revisions leave this service."""
from __future__ import annotations

import hashlib
import json
import threading
from functools import wraps
from types import SimpleNamespace
from . import safety

from openpyxl import load_workbook
from openpyxl.cell.cell import MergedCell
from openpyxl.utils import get_column_letter

from ..core import excel_io, masking, verify
from ..engines.base import PII_LABELS, USER_TYPES, Span, resolve_overlaps


def grid_locked(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        state = self._grid_state(args[0])
        with state.workflow_lock, self.grid_lock:
            return method(self, *args, **kwargs)
    return call


class SpreadsheetReview:
    # Serializes snapshot/edit/export in this local, single-process application.
    grid_lock = threading.RLock()

    def _grid_state(self, job_id):
        state = self.runner.get(job_id)
        if not state or state.status != "done" or any(s.status != "done" for s in state.files):
            raise ValueError("모든 파일의 자동 처리가 완료되어야 검토·다운로드할 수 있습니다.")
        return state

    @staticmethod
    def _revision(text, spans):
        return safety.cell_revision(text, spans)

    def _display_cell(self, value, stored, spans, style, acknowledged, review_below=None):
        text = "" if value is None else str(value)
        active = [s for s in spans if s["state"] == "active"]
        resolved = resolve_overlaps([Span(s["start"], s["end"], s["type"], s["score"]) for s in active])
        result = masking.apply_spans(text, resolved, style=style)
        pieces, cursor = [], 0
        for s in resolved:
            if s.start > cursor:
                pieces.append({"kind": "text", "text": text[cursor:s.start], "start": cursor})
            match = next(x for x in active if (x["start"], x["end"], x["type"]) == (s.start, s.end, s.type))
            pieces.append({"kind": "mask", "text": masking.apply_spans(text[s.start:s.end], [Span(0, s.end-s.start, s.type)], style=style).text,
                           "type": s.type, "label": PII_LABELS.get(s.type, s.type), "span_id": match["id"], "origin": match["origin"],
                           "start": s.start, "end": s.end})
            cursor = s.end
        if cursor < len(text):
            pieces.append({"kind": "text", "text": text[cursor:], "start": cursor})
        v = verify.verify_cell(text, result.text, span_count=len(active), damage_ratio=result.damage_ratio,
                               span_scores=[(s["type"], s["score"]) for s in active], review_below=review_below)
        revision = self._revision(text, spans)
        confirmed = acknowledged == revision
        suspect = v.must_fix
        priority = verify.needs_priority_review(v.flags, resolved)
        needs_review = (bool(v.flags) or priority) and not confirmed
        return {"id": stored["id"] if stored else None, "pieces": pieces, "display": result.text,
                "revision": revision, "masked": bool(active), "manual": any(s["origin"] == "user" for s in spans),
                "suspect": suspect, "needs_review": needs_review, "confirmed": confirmed,
                "reason": v.reason or ("주민번호·카드번호·계좌번호처럼 중요한 정보인데 모델이 확신하지 못했습니다. 제대로 가려졌는지 확인해 주세요." if priority else ""), "editable": bool(text),
                "released": [{"id": s["id"], "type": s["type"], "label": PII_LABELS.get(s["type"], s["type"])} for s in spans if s["state"] == "released"],
                "undo": [{"id": s["id"], "type": s["type"], "label": PII_LABELS.get(s["type"], s["type"])}
                         for s in active if s["origin"] == "user"]}

    @grid_locked
    def grid(self, job_id, file_idx=0, sheet=None):
        state = self._grid_state(job_id)
        db = self.open(job_id)
        if db is None:
            raise LookupError("작업 데이터가 없습니다.")
        try:
            stored = {(r["file_idx"], r["sheet"], r["row_no"], r["col_index"]): dict(r)
                      for r in db.conn.execute("SELECT * FROM cell")}
            all_spans = {}
            for s in db.conn.execute("SELECT * FROM span ORDER BY start, id"):
                all_spans.setdefault(s["cell_id"], []).append(dict(s))
            acknowledgements = db.get_meta("grid_ack", {})
            review_below = safety.review_below_of(db)
            layout, selected = [], None
            overall = {"required": 0, "confirmed": 0, "review": 0, "manual": 0, "masked": 0}
            for slot in state.files:
                wb = load_workbook(slot.path, data_only=False)
                try:
                    file = {"file_idx": slot.idx, "file": slot.name, "sheets": []}
                    for ws in wb:
                        plan = next((p for p in (slot.plan.sheets if slot.plan else []) if p.sheet == ws.title), None)
                        header_row = plan.header_row if plan else None
                        columns = []
                        unsafe_header = False
                        for ci in range(1, ws.max_column + 1):
                            value = ws.cell(header_row, ci).value if header_row else None
                            # Mask header values too; a mistaken header inference must not reveal detected PII.
                            key = (slot.idx, ws.title, header_row, ci)
                            rec = stored.get(key)
                            safe = self._display_cell(value, rec, all_spans.get(rec["id"], []) if rec else [], state.mask_style, None,
                                                       review_below=review_below)
                            formula_header = bool(header_row and ws.cell(header_row, ci).data_type == "f")
                            unsafe_header |= safe["needs_review"] or safe["suspect"] or formula_header
                            columns.append({"col_key": get_column_letter(ci), "col_index": ci,
                                            "header": "머리글 확인 필요" if safe["suspect"] or formula_header else safe["display"] if value is not None else ""})
                        info = {"sheet": ws.title, "columns": columns, "header_row": header_row,
                                "rows": ws.max_row - bool(header_row and not unsafe_header), "hidden": ws.sheet_state != "visible"}
                        file["sheets"].append(info)
                        is_selected = slot.idx == file_idx and ws.title == (sheet or wb.sheetnames[0])
                        rows, stats, issues = [], {"rows": info["rows"], "masked": 0, "review": 0, "manual": 0, "required": 0, "confirmed": 0}, []
                        for row in ws.iter_rows():
                            if row[0].row == header_row and not unsafe_header:
                                continue
                            cells = []
                            for raw in row:
                                ci, rn = raw.column, raw.row
                                address = f"{get_column_letter(ci)}{rn}"
                                rec = stored.get((slot.idx, ws.title, rn, ci))
                                spans = all_spans.get(rec["id"], []) if rec else []
                                cell = self._display_cell(raw.value, rec, spans, state.mask_style,
                                                          acknowledgements.get(f"{slot.idx}|{ws.title}|{address}"),
                                                          review_below=review_below)
                                cell.update({"row": rn, "col_index": ci, "col_key": get_column_letter(ci), "address": address})
                                if rec:
                                    _, flags, reason, required, hard = safety.check_cell(state, db, SimpleNamespace(**rec))
                                    confirmed = cell['confirmed'] or db.acknowledged(rec['id'])
                                    cell.update(required=required, confirmed=confirmed, suspect=hard,
                                                needs_review=required and not confirmed,
                                                reason=reason or ('내용을 읽어 보고 문제가 없으면 ‘확인 완료’를 눌러 주세요.' if required else ''))
                                else:
                                    policy = safety.policy_for(state, SimpleNamespace(file_idx=slot.idx, sheet=ws.title, col_key=get_column_letter(ci)))
                                    cell['required'] = cell['needs_review'] or cell['suspect']
                                    cell['needs_review'] = cell['required'] and not cell['confirmed']
                                    if cell['editable'] and policy.get('required_full'):
                                        cell.update(suspect=True, required=True, needs_review=True,
                                                    reason='개인정보가 들어 있는 열이라 칸 전체를 가려야 합니다. 칸 전체를 가려 주세요.')
                                stats['required'] += int(cell['required'])
                                stats['confirmed'] += int(cell['required'] and cell['confirmed'])
                                if raw.data_type == "f":
                                    cell.update({"display": "수식 셀", "pieces": [{"kind": "text", "text": "수식 셀"}], "editable": False,
                                                 "needs_review": True, "suspect": False, "reason": "수식이 들어 있는 칸이라 개인정보 검사를 할 수 없습니다. 수식을 값으로 바꿔 다시 올려 주세요."})
                                elif rec and rec["text"] != str(raw.value):
                                    cell.update({"editable": False, "needs_review": True,
                                                 "reason": "올린 뒤에 원본 파일이 바뀌어 처리한 내용과 맞지 않습니다. 파일을 다시 올려 주세요."})
                                if isinstance(raw, MergedCell):
                                    cell["editable"] = False
                                stats["masked"] += cell["masked"]
                                stats["manual"] += cell["manual"]
                                stats["review"] += cell["needs_review"] or cell["suspect"]
                                if cell["needs_review"] or cell["suspect"]:
                                    issues.append({"file_idx": slot.idx, "sheet": ws.title, "row": rn, "address": address, "reason": cell["reason"]})
                                cells.append(cell)
                            rows.append({"row": row[0].row, "cells": cells, "hidden": bool(ws.row_dimensions[row[0].row].hidden)})
                        for key in overall:
                            overall[key] += stats[key]
                        if not is_selected:
                            continue
                        selected = {"rows": rows, "stats": stats, "issues": issues,
                                    "notes": [f"머리글: {str(header_row) + '행 (자동 추정)' if header_row else '없음'} · 숨김 행·열도 표시하며 결과 파일의 숨김·병합·서식은 유지합니다."] +
                                             (["수식이 포함된 파일은 검증·다운로드가 제한됩니다. 값으로 변환 후 다시 업로드해 주세요."] if any(c.data_type == "f" for row in ws for c in row) else [])}
                    layout.append(file)
                finally:
                    wb.close()
            if selected is None:
                raise LookupError("해당 파일 또는 시트가 없습니다.")
            return {**selected, "overall": overall, "layout": layout, "edits": db.edit_log(), "edit_count": db.edit_count(),
                    "export_current": db.get_meta("grid_export_revision") == self._db_revision(db) and safety.workflow(state, db)["can_download"]}
        finally:
            db.close()

    @grid_locked
    def grid_original(self, job_id, file_idx, sheet, row, col):
        state = self._grid_state(job_id)
        slot = next((slot for slot in state.files if slot.idx == file_idx), None)
        if not slot:
            raise LookupError('파일을 찾을 수 없습니다.')
        wb = load_workbook(slot.path, data_only=False)
        try:
            if sheet not in wb.sheetnames:
                raise LookupError('시트를 찾을 수 없습니다.')
            ws = wb[sheet]
            if not 1 <= row <= ws.max_row or not 1 <= col <= ws.max_column:
                raise ValueError('셀 좌표를 확인해 주세요.')
            cell = ws.cell(row, col)
            return {'original': '수식 셀' if cell.data_type == 'f' else '' if cell.value is None else str(cell.value)}
        finally:
            wb.close()

    @grid_locked
    def grid_originals(self, job_id, file_idx, sheet):
        """시트 전체의 원문을 한 번에 준다. 원문 나란히 보기를 켰을 때만 부른다. 키는 "행:열"."""
        state = self._grid_state(job_id)
        slot = next((slot for slot in state.files if slot.idx == file_idx), None)
        if not slot:
            raise LookupError('파일을 찾을 수 없습니다.')
        wb = load_workbook(slot.path, data_only=False)
        try:
            if sheet not in wb.sheetnames:
                raise LookupError('시트를 찾을 수 없습니다.')
            cells = {}
            for row in wb[sheet].iter_rows():
                for raw in row:
                    if raw.value is not None:
                        cells[f"{raw.row}:{raw.column}"] = '수식 셀' if raw.data_type == 'f' else str(raw.value)
            return {'cells': cells}
        finally:
            wb.close()

    @staticmethod
    def _db_revision(db):
        # Includes acknowledgements, legacy retypes/releases, and processed state.
        content = [list(r) for r in db.conn.execute("SELECT * FROM span ORDER BY id")]
        return SpreadsheetReview._revision(str(db.edit_count()), [content, db.get_meta("grid_ack", {})])

    @grid_locked
    def grid_edit(self, job_id, file_idx, sheet, row, col, revision, *, start=None, end=None, typ=None, acknowledge=False, undo=None, span_id=None, span_action=None):
        with self.grid_lock:
            snapshot = self.grid(job_id, file_idx, sheet)
            cell = next((c for r in snapshot["rows"] if r["row"] == row for c in r["cells"] if c["col_index"] == col), None)
            if not cell or cell["revision"] != revision:
                raise ValueError("셀이 변경되었습니다. 새로고침 후 다시 선택해 주세요.")
            if not cell["editable"]:
                raise ValueError("빈 셀·병합 종속 셀·수식은 수정할 수 없습니다.")
            db = self.open(job_id)
            try:
                if span_id is not None:
                    spans = db.cell_detail(cell["id"])["spans"] if cell["id"] else []
                    target = next((s for s in spans if s["id"] == span_id), None)
                    if not target or span_action not in ("release", "restore", "retype"):
                        raise ValueError("이 셀의 탐지 항목을 선택해 주세요.")
                    if span_action == "retype":
                        if typ not in USER_TYPES:
                            raise ValueError("개인정보 유형을 확인해 주세요.")
                        db.set_span_type(span_id, typ)
                    else:
                        if span_action == "restore" and any(s["id"] != span_id and s["state"] == "active" and target["start"] < s["end"] and s["start"] < target["end"] for s in spans):
                            raise ValueError("이미 마스킹된 구간과 겹쳐 복원할 수 없습니다.")
                        db.set_span_state(span_id, "active" if span_action == "restore" else "released")
                elif acknowledge:
                    if cell["suspect"]:
                        raise ValueError("미마스킹 의심 항목은 먼저 추가 마스킹해 주세요.")
                    if cell['id'] is None:
                        slot = next(s for s in self.runner.get(job_id).files if s.idx == file_idx)
                        wb = load_workbook(slot.path)
                        try:
                            text = str(wb[sheet].cell(row, col).value)
                        finally:
                            wb.close()
                        db.add_cells(file_idx, [excel_io.CellRef(sheet, row, col, cell['col_key'], text)])
                        cell_id = db.conn.execute('SELECT id FROM cell WHERE file_idx=? AND sheet=? AND row_no=? AND col_index=?', (file_idx, sheet, row, col)).fetchone()['id']
                        db.save_result(cell_id, [], flags=[], reason='', damage_ratio=0)
                        db.commit()
                    ack = db.get_meta("grid_ack", {})
                    ack[f"{file_idx}|{sheet}|{cell['address']}"] = revision
                    db.set_meta("grid_ack", ack)
                elif undo is not None:
                    if not any(s["id"] == undo for s in cell["undo"]):
                        raise ValueError("이 셀의 수동 마스킹만 되돌릴 수 있습니다.")
                    db.set_span_state(undo, "released")
                else:
                    if typ not in USER_TYPES:
                        raise ValueError("개인정보 유형을 확인해 주세요.")
                    if start is None or end is None or start < 0 or end <= start:
                        raise ValueError("셀 안에서 가릴 텍스트를 선택해 주세요.")
                    # Display offsets are Python code points. Only untouched pieces can be selected.
                    offset, original_start, original_end = 0, None, None
                    for p in cell["pieces"]:
                        length = len(p["text"])
                        if start < offset + length and end > offset:
                            if p["kind"] != "text" or "start" not in p:
                                raise ValueError("이미 마스킹된 구간과 겹칩니다.")
                            if original_start is None:
                                original_start = p["start"] + start - offset
                            original_end = p["start"] + min(end-offset, length)
                        offset += length
                    if original_start is None or end > offset or not cell["display"][start:end].strip():
                        raise ValueError("선택 범위를 확인해 주세요.")
                    cell_id = cell["id"]
                    if cell_id is None:
                        slot = next(s for s in self.runner.get(job_id).files if s.idx == file_idx)
                        wb = load_workbook(slot.path)
                        try:
                            text = str(wb[sheet].cell(row, col).value)
                        finally:
                            wb.close()
                        db.add_cells(file_idx, [excel_io.CellRef(sheet, row, col, cell["col_key"], text)])
                        cell_id = db.conn.execute("SELECT id FROM cell WHERE file_idx=? AND sheet=? AND row_no=? AND col_index=?", (file_idx, sheet, row, col)).fetchone()["id"]
                        db.save_result(cell_id, [], flags=[], reason="", damage_ratio=0)
                        db.commit()
                    self.add_span(job_id, cell_id, original_start, original_end, typ)
                db.set_meta("validation", {})
                return {"ok": True}
            finally:
                db.close()

    @grid_locked
    def validate_grid(self, job_id, *, rebuild=False):
        with self.grid_lock:
            state = self._grid_state(job_id)
            issues = []
            for slot in state.files:
                if slot.path.suffix.lower() == ".xlsm":
                    issues.append({"reason": "매크로 파일은 .xlsx 변환 시 VBA가 보존되지 않습니다. .xlsx로 변환 후 다시 업로드해 주세요.", "file_idx": slot.idx})
            db = self.open(job_id)
            try:
                if db.conn.execute("SELECT COUNT(*) FROM cell WHERE processed=0").fetchone()[0]:
                    issues.append({"reason": "처리하지 않은 셀이 남아 있습니다."})
                revision = self._db_revision(db)
                if issues:
                    return {"ok": False, "issues": issues}
                if rebuild:
                    self.rebuild(job_id)
                    report = self.validate(job_id)
                    if not report['can_download']:
                        return {'ok': False, 'issues': [{'reason': reason} for reason in report['blockers']]}
                elif db.get_meta("grid_export_revision") != revision:
                    return {"ok": False, "issues": [{"reason": "최종 검증 및 엑셀 다운로드를 먼저 실행해 주세요."}]}
                # Compare every original cell to the exact expected exported value, including skipped columns.
                for slot in state.files:
                    if not slot.out_path or not slot.out_path.is_file():
                        issues.append({"reason": "결과 파일이 없습니다.", "file_idx": slot.idx})
                        continue
                    src, out = load_workbook(slot.path), load_workbook(slot.out_path)
                    try:
                        if src.sheetnames != out.sheetnames:
                            issues.append({"reason": "시트 구조가 일치하지 않습니다.", "file_idx": slot.idx})
                            continue
                        replacements = {}
                        for rec in db.conn.execute("SELECT * FROM cell WHERE file_idx=?", (slot.idx,)):
                            replacements[(rec["sheet"], rec["row_no"], rec["col_index"])] = masking.apply_spans(rec["text"], db.active_spans(rec["id"]), style=state.mask_style).text
                        for ws in src:
                            ow = out[ws.title]
                            if (ws.max_row, ws.max_column, str(ws.merged_cells), ws.sheet_state) != (ow.max_row, ow.max_column, str(ow.merged_cells), ow.sheet_state):
                                issues.append({"reason": "행·열·병합 구조가 일치하지 않습니다.", "file_idx": slot.idx, "sheet": ws.title})
                            for row in ws:
                                for cell in row:
                                    expected = replacements.get((ws.title, cell.row, cell.column), cell.value)
                                    if cell.value is not None and str(cell.value) == expected and cell.data_type != 'f':
                                        expected = cell.value
                                    if ow.cell(cell.row, cell.column).value != expected or cell.data_type == "f":
                                        issues.append({"reason": "결과 데이터가 일치하지 않거나 수식이 포함되어 있습니다.", "file_idx": slot.idx, "sheet": ws.title, "row": cell.row, "address": cell.coordinate})
                    finally:
                        src.close()
                        out.close()
                if not issues and rebuild:
                    db.set_meta("grid_export_revision", revision)
                return {"ok": not issues, "issues": issues}
            finally:
                db.close()
