"""엑셀 읽기·쓰기.

읽기는 두 번 한다.
 1) 프로파일링 — read_only 스트리밍으로 열 성격만 판정한다 (메모리 적음)
 2) 수집 — 자유 텍스트로 판정된 열의 셀만 읽는다

쓰기는 원본을 열어 해당 셀만 바꾼다. 다른 열·서식은 손대지 않는다.
원본 파일은 절대 수정하지 않고 새 파일로 저장한다.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from .column_profile import (
    SAMPLE_SIZE,
    VERDICT_FREETEXT,
    ColumnProfile,
    profile_column,
)

log = logging.getLogger(__name__)

#: 머리글 후보를 찾을 때 훑는 행 수. 판정에는 쓰지 않고 참고용 이름만 뽑는다.
HEADER_SCAN_ROWS = 10
#: 이 길이를 넘는 셀은 자르지 않고 그대로 두되 경고한다 (엑셀 셀 상한)
EXCEL_CELL_LIMIT = 32767


@dataclass
class SheetPlan:
    sheet: str
    rows: int
    header_row: int | None
    columns: list[ColumnProfile] = field(default_factory=list)
    #: 열 번호 → 표본 값. 같은 양식 파일끼리 표본을 합쳐 다시 판정할 때 쓴다.
    #: 그룹 판정이 끝나면 비운다 (메모리).
    samples: dict[int, list] = field(default_factory=dict)
    #: 머리글로 만든 양식 서명. 이게 같으면 같은 양식으로 본다.
    signature: tuple[str, ...] = ()

    @property
    def target_columns(self) -> list[ColumnProfile]:
        return [c for c in self.columns if c.verdict == VERDICT_FREETEXT]

    @property
    def structured_warnings(self) -> list[ColumnProfile]:
        return [c for c in self.columns if c.structured_pii]


@dataclass
class WorkbookPlan:
    path: Path
    sheets: list[SheetPlan] = field(default_factory=list)
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def total_rows(self) -> int:
        return sum(s.rows for s in self.sheets)

    @property
    def total_cells(self) -> int:
        return sum(s.rows * len(s.target_columns) for s in self.sheets)


@dataclass
class CellRef:
    sheet: str
    row: int                 # 1부터 (엑셀 좌표 그대로)
    col_index: int           # 1부터
    col_key: str
    text: str


# --------------------------------------------------------------------- #
# 1단계 — 프로파일링


def plan_workbook(path: Path, *, sheets: list[str] | None = None) -> WorkbookPlan:
    plan = WorkbookPlan(path=path)
    try:
        wb = load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:
        plan.error = _friendly(exc)
        return plan

    try:
        names = sheets or wb.sheetnames
        for name in names:
            if name not in wb.sheetnames:
                log.warning("시트를 찾을 수 없습니다: %s", name)
                continue
            plan.sheets.append(_plan_sheet(wb[name], name))
    finally:
        wb.close()

    if not plan.sheets:
        plan.error = "읽을 수 있는 시트가 없습니다"
    return plan


def _plan_sheet(ws, name: str) -> SheetPlan:
    columns: dict[int, list[object]] = {}
    row_count = 0
    first_rows: list[tuple] = []

    for row in ws.iter_rows(values_only=True):
        row_count += 1
        if row_count <= HEADER_SCAN_ROWS:
            first_rows.append(row)
        if row_count > SAMPLE_SIZE + HEADER_SCAN_ROWS:
            continue
        for i, value in enumerate(row, start=1):
            columns.setdefault(i, []).append(value)

    header_row, headers = _guess_header(first_rows)

    profiles: list[ColumnProfile] = []
    samples: dict[int, list] = {}
    for i in sorted(columns):
        values = columns[i]
        # 머리글로 추정된 행의 값은 표본에서 뺀다
        if header_row:
            values = values[header_row:]
        samples[i] = values[:SAMPLE_SIZE]
        profiles.append(
            profile_column(
                get_column_letter(i),
                i,
                values,
                header_guess=headers.get(i, ""),
            )
        )

    return SheetPlan(
        sheet=name, rows=row_count, header_row=header_row,
        columns=profiles, samples=samples,
        signature=sheet_signature(headers, len(columns)),
    )


def sheet_signature(headers: dict[int, str], col_count: int) -> tuple[str, ...]:
    """양식 서명. 머리글이 같으면 같은 양식으로 본다.

    머리글을 찾지 못한 시트는 열 개수만으로 서명을 만든다. 그러면 우연히 열 수가
    같은 다른 양식이 묶일 수 있어서, 앞에 표시를 붙여 구분한다.
    """
    if not headers:
        return ("__nohdr__", str(col_count))
    # 뒤쪽 빈 머리글은 떼어낸다. 열을 하나 더 쓴 파일이 다른 양식으로 갈리지 않게
    cells = [headers.get(i, "").strip() for i in range(1, col_count + 1)]
    while cells and not cells[-1]:
        cells.pop()
    return tuple(cells)


def _guess_header(first_rows: list[tuple]) -> tuple[int | None, dict[int, str]]:
    """머리글 행을 추정한다. 참고용 이름을 얻기 위한 것이고 판정에는 쓰지 않는다.

    머리글 행의 특징으로 점수를 매긴다.
     - 값이 2개 이상이고 서로 중복이 없다 (필수)
     - 전부 짧은 문자열이다 (숫자·날짜·장문이 섞이면 데이터 행이다)
     - 바로 아래 행에 값이 비슷하게 많다 (머리글 다음엔 데이터가 온다)

    단순히 "비어 있지 않은 칸이 가장 많은 행"으로 고르면, 머리글에 빈 칸이
    하나 있을 때 데이터 행을 머리글로 착각한다.
    """
    best: tuple[int, float] | None = None

    for idx, row in enumerate(first_rows, start=1):
        if not row:
            continue
        values = [v for v in row if v is not None and str(v).strip()]
        cells = [str(v).strip() for v in values]
        if len(cells) < 2:
            continue

        score = float(len(cells))

        # 머리글은 전부 짧은 문자열이다
        all_text = all(isinstance(v, str) for v in values)
        all_short = all(len(c) <= 30 for c in cells)
        if all_text:
            score += len(cells) * 0.5
        else:
            score -= len(cells) * 0.5      # 숫자·날짜가 섞였으면 데이터 행에 가깝다
        if not all_short:
            score -= len(cells) * 0.5

        # 머리글 다음 행에는 데이터가 온다
        if idx < len(first_rows):
            below = first_rows[idx]
            filled = sum(1 for v in (below or ()) if v is not None and str(v).strip())
            if filled >= len(cells) - 1:
                score += 2.0
            elif filled == 0:
                score -= 2.0               # 아래가 빈 줄이면 보고서 제목일 가능성

        # 같은 점수면 위쪽 행을 쓴다 (머리글은 보통 데이터보다 위에 있다)
        if best is None or score > best[1]:
            best = (idx, score)

    if best is None:
        return None, {}

    row_no = best[0]
    row = first_rows[row_no - 1]
    headers = {
        i: str(v).strip()
        for i, v in enumerate(row, start=1)
        if v is not None and str(v).strip()
    }
    return row_no, headers


def apply_overrides(plan: WorkbookPlan, overrides: dict[tuple[str, str], str]) -> int:
    """사람이 바꾼 열 판정을 적용한다.

    overrides 의 키는 (시트명, 열문자), 값은 'freetext' 또는 'skip'.
    자동 판정이 담당자 양식과 맞지 않을 때 재빌드 없이 넘기기 위한 장치다.
    """
    changed = 0
    for sheet_plan in plan.sheets:
        for col in sheet_plan.columns:
            want = overrides.get((sheet_plan.sheet, col.col_key))
            if want and want != col.verdict:
                col.verdict = want
                col.reason = (
                    "사람이 직접 지정했습니다 (자동 판정: " + (col.reason or "—") + ")"
                )
                if "manual" not in col.flags:
                    col.flags.append("manual")
                changed += 1
    return changed


# --------------------------------------------------------------------- #
# 2단계 — 수집


def read_cells(path: Path, plan: WorkbookPlan) -> list[CellRef]:
    """자유 텍스트로 판정된 열의 셀만 읽는다."""
    out: list[CellRef] = []
    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        for sheet_plan in plan.sheets:
            targets = {c.col_index: c.col_key for c in sheet_plan.target_columns}
            if not targets:
                continue
            ws = wb[sheet_plan.sheet]
            skip_row = sheet_plan.header_row or 0
            for r, row in enumerate(ws.iter_rows(values_only=True), start=1):
                if r <= skip_row:
                    continue
                for ci, key in targets.items():
                    if ci > len(row):
                        continue
                    value = row[ci - 1]
                    if value is None:
                        continue
                    text = str(value)
                    if not text.strip():
                        continue
                    out.append(CellRef(sheet_plan.sheet, r, ci, key, text))
    finally:
        wb.close()
    return out


# --------------------------------------------------------------------- #
# 3단계 — 쓰기


def write_masked(
    src: Path,
    dst: Path,
    replacements: dict[tuple[str, int, int], str],
) -> None:
    """원본을 열어 지정된 셀만 바꿔 새 파일로 저장한다.

    replacements 의 키는 (시트명, 행, 열인덱스) — 모두 1부터.
    원본 파일은 수정하지 않는다.
    """
    wb = load_workbook(src, keep_links=False)  # 원본은 읽기만 하고 별도 XLSX에 쓴다
    try:
        for (sheet, row, col), text in replacements.items():
            if sheet not in wb.sheetnames:
                continue
            if len(text) > EXCEL_CELL_LIMIT:
                log.warning("셀이 너무 깁니다. 잘립니다: %s!%s%s", sheet, get_column_letter(col), row)
                text = text[:EXCEL_CELL_LIMIT]
            cell = wb[sheet].cell(row=row, column=col)
            if cell.value is not None and str(cell.value) == text and cell.data_type != "f":
                continue
            cell.value = text
            cell.data_type = "s"
        dst.parent.mkdir(parents=True, exist_ok=True)
        # 파일 속성에 원본 작성자 등의 개인정보가 복사되지 않도록 한다.
        from openpyxl.packaging.core import DocumentProperties
        wb.properties = DocumentProperties(creator='VOCPLject', lastModifiedBy='VOCPLject')
        wb.save(dst)
    finally:
        wb.close()


def _friendly(exc: Exception) -> str:
    msg = str(exc)
    low = msg.lower()
    if "password" in low or "encrypted" in low:
        return "암호가 걸린 파일입니다 — 열 수 없습니다"
    if "not a zip file" in low or "badzipfile" in low:
        return "엑셀 파일이 아니거나 손상되었습니다"
    if "xls" in low and "support" in low:
        return "구형 .xls 형식은 지원하지 않습니다 — .xlsx로 저장해 주세요"
    # 예외 문구에는 셀 내용이나 경로가 섞일 수 있어 응답에 넣지 않는다
    return "파일을 읽을 수 없습니다. 엑셀 파일이 손상됐거나 지원하지 않는 형식일 수 있습니다"
