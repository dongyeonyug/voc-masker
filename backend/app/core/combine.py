"""마스킹된 엑셀 여러 개를 한 파일로 합친다.

열 구조(머리글)가 같은 파일은 한 시트로 모으고, 다른 파일은 각자 시트를 받는다.
합친 행이 어느 파일의 어느 시트에서 왔는지 알 수 없으면 쓸 수 없으므로 '출처 파일'·'출처 시트' 열을 맨 앞에 넣는다.

서식은 가져오지 않는다. 통합본은 분석용이고, 서식이 필요하면 개별 파일을 쓴다.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

log = logging.getLogger(__name__)

HEAD_FILL = PatternFill("solid", fgColor="E8E8E4")
INVALID_SHEET = re.compile(r"[\[\]\*/\\?:]")
MAX_SHEET_NAME = 31


def combine(
    sources: list[tuple[Path, str]],
    dst: Path,
    *,
    header_rows: dict[str, int] | None = None,
    skip_sheets: set[tuple[str, str]] | None = None,
) -> dict:
    """sources: [(마스킹된 파일 경로, 원본 표시 이름)]
    skip_sheets: {(원본 표시 이름, 시트 이름)} — 통합본에 넣지 않을 시트(시트 제외)

    돌려주는 값: {"groups": n, "rows": n, "sheets": [이름…], "note": str}
    """
    header_rows = header_rows or {}
    skip_sheets = skip_sheets or set()
    # 서명(머리글 튜플) → [(표시이름, 머리글, [데이터행…])]
    groups: dict[tuple, list[tuple[str, str, list, list[list]]]] = {}

    for path, display in sources:
        if not path.is_file():
            continue
        wb = load_workbook(path, read_only=True, data_only=True)
        try:
            for sheet in wb.sheetnames:
                # 처리하지 않기로 한 시트는 원본 그대로이므로 합치지 않는다
                if (display, sheet) in skip_sheets:
                    continue
                ws = wb[sheet]
                rows = [list(r) for r in ws.iter_rows(values_only=True)]
                if not rows:
                    continue
                head_idx = (header_rows.get(f"{display}|{sheet}") or _find_header(rows)) - 1
                if head_idx < 0 or head_idx >= len(rows):
                    head_idx = 0
                head = [_s(v) for v in rows[head_idx]]
                body = [r for r in rows[head_idx + 1:] if any(v is not None and _s(v) for v in r)]
                if not body:
                    continue
                sig = tuple(head)
                groups.setdefault(sig, []).append((f"{display}", sheet, head, body))
        finally:
            wb.close()

    if not groups:
        raise RuntimeError("합칠 내용이 없습니다")

    wb_out = Workbook()
    wb_out.remove(wb_out.active)
    total_rows = 0
    used_names: set[str] = set()
    sheet_names: list[str] = []

    # 행이 많은 그룹부터 — 가장 중요한 통합 시트가 앞에 온다
    ordered = sorted(groups.items(), key=lambda kv: -sum(len(b) for _, _, _, b in kv[1]))

    for gi, (sig, members) in enumerate(ordered):
        name = _sheet_name(members, gi, len(ordered), used_names)
        sheet_names.append(name)
        ws = wb_out.create_sheet(name)

        head = ["출처 파일", "출처 시트"] + list(members[0][2])
        for ci, h in enumerate(head, start=1):
            c = ws.cell(row=1, column=ci, value=h)
            c.font = Font(bold=True)
            c.fill = HEAD_FILL

        r = 2
        for display, sheet, _, body in members:
            for row in body:
                ws.cell(row=r, column=1, value=display)
                ws.cell(row=r, column=2, value=sheet)
                for ci, value in enumerate(row, start=3):
                    ws.cell(row=r, column=ci, value=value)
                r += 1
        total_rows += r - 2

        ws.freeze_panes = "A2"
        ws.column_dimensions["A"].width = 30
        ws.column_dimensions["B"].width = 18
        for ci in range(3, len(head) + 1):
            ws.column_dimensions[get_column_letter(ci)].width = 18

    dst.parent.mkdir(parents=True, exist_ok=True)
    wb_out.save(dst)

    note = (
        f"열 구조가 같은 파일을 {len(ordered)}개 시트로 모았습니다."
        if len(ordered) > 1
        else "열 구조가 같아 한 시트로 합쳤습니다."
    )
    return {"groups": len(ordered), "rows": total_rows, "sheets": sheet_names, "note": note}


# --------------------------------------------------------------------- #


def _find_header(rows: list[list]) -> int:
    """머리글 행 번호(1부터). excel_io 와 같은 규칙을 쓴다."""
    best: tuple[int, int] | None = None
    for idx, row in enumerate(rows[:10], start=1):
        cells = [_s(v) for v in row if v is not None and _s(v)]
        if len(cells) < 2 or len(set(cells)) != len(cells):
            continue
        if best is None or len(cells) > best[1]:
            best = (idx, len(cells))
    return best[0] if best else 1


def _sheet_name(members, index: int, group_count: int, used: set[str]) -> str:
    if group_count == 1:
        base = "통합"
    elif len(members) > 1:
        base = f"통합{index + 1}"
    else:
        # 시트 하나뿐인 양식: 어느 파일의 어느 시트인지 이름에서 알 수 있게 한다
        stem = Path(members[0][0]).stem
        base = f"{stem}_{members[0][1]}" if stem else f"시트{index + 1}"
    base = INVALID_SHEET.sub("_", base)[:MAX_SHEET_NAME] or f"시트{index + 1}"
    name, n = base, 2
    while name in used:
        suffix = f"_{n}"
        name = base[: MAX_SHEET_NAME - len(suffix)] + suffix
        n += 1
    used.add(name)
    return name


def _s(value) -> str:
    return "" if value is None else str(value).strip()
