"""M1 검증 — 통합 다운로드 · 열 판정 수동 변경 · 머리글 추정 보강.

실행:  cd backend && python -m tests.test_m1
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openpyxl import Workbook, load_workbook

from app.core import combine, excel_io
from app.core.column_profile import VERDICT_FREETEXT, VERDICT_SKIP
from tests.make_sample import build

PASS, FAIL = "  ✓", "  ✗"
failures: list[str] = []


def check(label: str, cond: bool, detail: str = "") -> None:
    print((PASS if cond else FAIL), label, ("— " + detail if detail else ""))
    if not cond:
        failures.append(label)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="m1_"))

    # 1) 머리글 추정 보강 ------------------------------------------------
    print("\n[1] 머리글 추정 — 머리글에 빈 칸이 있어도 데이터 행에 속지 않는다")
    tricky = tmp / "머리글_빈칸.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "접수"
    ws["A1"] = "2026년 민원 접수 현황"               # 보고서 제목 (한 칸)
    # 3행이 머리글인데 D열이 비어 있다 → 비어 있지 않은 칸 3개
    for i, h in enumerate(["민원번호", "제목", "본문"], start=1):
        ws.cell(row=3, column=i, value=h)
    # 데이터 행은 4칸이 다 차 있다 → 단순 개수로는 데이터 행이 이긴다
    for r in range(4, 24):
        ws.cell(row=r, column=1, value=f"2026-{r:04d}")
        ws.cell(row=r, column=2, value=f"민원 제목 {r} 번 문의드립니다")
        ws.cell(row=r, column=3, value=f"본문입니다. 연락처 010-0447-{2000 + r} 로 주세요. " * 4)
        ws.cell(row=r, column=4, value=r)
    wb.save(tricky)

    plan = excel_io.plan_workbook(tricky)
    sheet = plan.sheets[0]
    check("머리글을 3행으로 찾았다", sheet.header_row == 3, f"header_row={sheet.header_row}")
    heads = {c.col_key: c.header_guess for c in sheet.columns}
    check("머리글 이름을 맞게 읽었다", heads.get("C") == "본문", str(heads))

    # 2) 열 판정 수동 변경 ----------------------------------------------
    print("\n[2] 열 판정 수동 변경")
    src = build(tmp / "고객의소리.xlsx")
    plan2 = excel_io.plan_workbook(src)
    s2 = next(s for s in plan2.sheets if s.sheet == "접수현황")
    before = {c.col_key: c.verdict for c in s2.columns}
    check("기본 판정 — E(연락처)는 건너뜀", before.get("E") == VERDICT_SKIP)
    check("기본 판정 — G(본문)는 처리", before.get("G") == VERDICT_FREETEXT)

    changed = excel_io.apply_overrides(
        plan2,
        {("접수현황", "E"): VERDICT_FREETEXT, ("접수현황", "G"): VERDICT_SKIP},
    )
    after = {c.col_key: c.verdict for c in s2.columns}
    check("2개 열이 바뀌었다", changed == 2, f"changed={changed}")
    check("E를 처리로 바꿨다", after.get("E") == VERDICT_FREETEXT)
    check("G를 건너뜀으로 바꿨다", after.get("G") == VERDICT_SKIP)
    manual = [c.col_key for c in s2.columns if "manual" in c.flags]
    check("수동 변경 표시가 남는다", set(manual) == {"E", "G"}, str(manual))
    reason = next(c.reason for c in s2.columns if c.col_key == "E")
    check("원래 판정 근거가 보존된다", "자동 판정" in reason, reason[:50])

    cells = excel_io.read_cells(src, plan2)
    check("바뀐 판정대로 셀을 읽는다", all(c.col_key in ("E", "F") for c in cells),
          str(sorted({c.col_key for c in cells})))

    # 3) 통합 다운로드 ---------------------------------------------------
    print("\n[3] 통합 엑셀")
    a = tmp / "2026년01월_마스킹.xlsx"
    b = tmp / "2026년02월_마스킹.xlsx"
    c_diff = tmp / "다른양식_마스킹.xlsx"
    _mini(a, ["민원번호", "제목", "본문"], 5, prefix="A")
    _mini(b, ["민원번호", "제목", "본문"], 7, prefix="B")
    _mini(c_diff, ["접수번호", "내용"], 3, prefix="C")

    dst = tmp / "통합.xlsx"
    info = combine.combine([(a, a.name), (b, b.name), (c_diff, c_diff.name)], dst)
    check("통합 파일이 생겼다", dst.is_file())
    check("열 구조별로 2개 그룹", info["groups"] == 2, str(info))
    check("행 수가 맞다 (5+7+3)", info["rows"] == 15, str(info["rows"]))

    out = load_workbook(dst, data_only=True)
    first = out[out.sheetnames[0]]
    check("출처 파일 열이 맨 앞에 있다", first["A1"].value == "출처 파일", str(first["A1"].value))
    check("출처 시트 열이 그 다음에 있다", first["B1"].value == "출처 시트", str(first["B1"].value))
    check("원래 머리글이 뒤에 온다", first["C1"].value == "민원번호", str(first["C1"].value))
    sources = {first.cell(row=r, column=1).value for r in range(2, 14)}
    check("두 파일의 행이 섞여 들어갔다", sources == {a.name, b.name}, str(sources))
    check("열 구조가 다른 파일은 별도 시트", len(out.sheetnames) == 2, str(out.sheetnames))
    out.close()

    print("\n" + "─" * 62)
    if failures:
        print(f"실패 {len(failures)}건")
        for f in failures:
            print("  -", f)
        return 1
    print("전체 통과")
    print(f"산출물: {tmp}")
    return 0


def _mini(path: Path, head: list[str], rows: int, *, prefix: str) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "접수"
    for i, h in enumerate(head, start=1):
        ws.cell(row=1, column=i, value=h)
    for r in range(2, 2 + rows):
        for i in range(1, len(head) + 1):
            ws.cell(row=r, column=i, value=f"{prefix}{r}-{i}")
    wb.save(path)


if __name__ == "__main__":
    raise SystemExit(main())
