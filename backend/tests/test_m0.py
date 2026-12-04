"""M0 왕복 검증 — 엑셀 넣고 마스킹된 엑셀이 나오는지.

실행:  cd backend && python -m tests.test_m0
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openpyxl import load_workbook

from app.core import excel_io, masking, verify
from app.core.column_profile import VERDICT_FREETEXT
from app.engines import regex_only
from app.engines.base import sanitize
from tests.make_sample import build

PASS, FAIL = "  ✓", "  ✗"
failures: list[str] = []


def check(label: str, cond: bool, detail: str = "") -> None:
    print((PASS if cond else FAIL), label, ("— " + detail if detail else ""))
    if not cond:
        failures.append(label)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="m0_"))
    src = build(tmp / "고객의소리_2026년04월.xlsx")
    print(f"\n샘플: {src}\n")

    # 1) 열 판정 --------------------------------------------------------
    print("[1] 열 성격 판정 (열 이름을 읽지 않음)")
    plan = excel_io.plan_workbook(src)
    check("파일을 읽었다", plan.ok, plan.error or "")

    sheet = next(s for s in plan.sheets if s.sheet == "접수현황")
    check("머리글 행을 3행으로 찾았다", sheet.header_row == 3, f"header_row={sheet.header_row}")

    verdicts = {c.col_key: c.verdict for c in sheet.columns}
    for col in sheet.columns:
        print(f"      {col.col_key} {col.header_guess:<12} "
              f"평균 {col.avg_len:5.1f}자  고유 {col.distinct_ratio:4.2f}  "
              f"→ {col.verdict:9} {col.reason}")

    check("본문(G)을 자유 텍스트로 판정", verdicts.get("G") == VERDICT_FREETEXT)
    check("제목(F)을 자유 텍스트로 판정", verdicts.get("F") == VERDICT_FREETEXT)
    check("등록일자(B)를 건너뜀", verdicts.get("B") == "skip")
    check("접수경로(C)를 건너뜀", verdicts.get("C") == "skip")

    warn = {c.col_key: c.structured_pii for c in sheet.columns if c.structured_pii}
    print(f"      정형 개인정보 열 경고: {warn}")
    check("신청인명(D)을 이름 열로 경고", warn.get("D") == "name")
    check("연락처(E)를 전화 열로 경고", warn.get("E") == "phone")

    # 2) 셀 수집 --------------------------------------------------------
    print("\n[2] 셀 수집")
    all_cells = excel_io.read_cells(src, plan)
    cells = [c for c in all_cells if c.sheet == "접수현황"]
    check("셀을 읽었다", len(cells) > 0, f"{len(cells)}개 (전체 {len(all_cells)}개)")
    check("머리글 행은 포함하지 않았다", all(c.row > 3 for c in cells))
    check("건너뛴 열은 읽지 않았다", all(c.col_key in ("F", "G") for c in cells))
    stats_cells = [c for c in all_cells if c.sheet == "통계"]
    check("표본이 적은 통계 시트는 처리하지 않았다", not stats_cells, f"{len(stats_cells)}개")

    # 3) 엔진 탐지 ------------------------------------------------------
    print("\n[3] 더미 엔진 탐지")
    engine = regex_only.Engine()
    texts = [c.text for c in cells]
    raw = engine.detect(texts)
    spans = sanitize(texts, raw, engine.types, engine_name=engine.name)
    total = sum(len(s) for s in spans)
    check("출력 길이가 입력과 같다", len(spans) == len(texts))
    check("개인정보를 찾았다", total > 0, f"{total}개")

    first = next((i for i, c in enumerate(cells) if "85512" in c.text), None)
    assert first is not None
    found = {s.type for s in spans[first]}
    print(f"      1번 본문에서 찾은 유형: {sorted(found)}")
    for want in ("phone", "email", "card_no", "account_no", "ticket_no", "seat_no"):
        check(f"{want} 를 찾았다", want in found)

    # 4) 대표번호·열차번호는 가리지 않는다 -------------------------------
    print("\n[4] 개인정보가 아닌 것은 가리지 않는다")
    for i, cell in enumerate(cells):
        for s in spans[i]:
            value = cell.text[s.start:s.end]
            check_fail = "1544-7788" in value or value.startswith("KTX")
            if check_fail:
                failures.append(f"대표번호/열차번호를 가렸다: {value}")
                print(FAIL, f"가리면 안 되는 값을 가렸다 — {value}")
    clean_idx = next(i for i, c in enumerate(cells) if "23,700" in c.text)
    clean_text = masking.apply_spans(cells[clean_idx].text, spans[clean_idx]).text
    check("대표번호 1544-7788 가 남아 있다", "1544-7788" in clean_text)
    check("열차번호 KTX 101 이 남아 있다", "KTX 101" in clean_text)
    check("금액 23,700원 이 남아 있다", "23,700원" in clean_text)

    # 5) 마스킹 ---------------------------------------------------------
    print("\n[5] 토큰 치환")
    res = masking.apply_spans(cells[first].text, spans[first])
    print("      " + res.text[:150] + " …")
    check("토큰이 들어갔다", "[전화번호]" in res.text and "[카드번호]" in res.text)

    # 가린 글자 비율은 원문 길이로 나눠야 한다. 토큰 치환은 길이를 줄이므로
    # 마스킹된 텍스트 길이로 나누면 비율이 부풀려진다.
    probe_text = "연락처 010-0447-2918 입니다"
    probe = masking.apply_spans(probe_text, engine.detect([probe_text])[0])
    expected = len("010-0447-2918") / len(probe_text)
    check(
        "가린 글자 비율을 원문 기준으로 계산한다",
        abs(probe.damage_ratio - expected) < 1e-9,
        f"{probe.damage_ratio:.3f} (기대 {expected:.3f})",
    )

    # 6) 재검사 ---------------------------------------------------------
    print("\n[6] 처리 후 재검사 (안전망)")
    v = verify.verify_cell(
        cells[first].text, res.text,
        span_count=len(spans[first]), damage_ratio=res.damage_ratio,
    )
    check("정상 처리된 셀에 잔존 경고가 없다", verify.FLAG_RESIDUAL not in v.flags, str(v.flags))

    bad = verify.verify_cell(
        "연락처 010-0447-2918 입니다", "연락처 010-0447-2918 입니다",
        span_count=0, damage_ratio=0.0,
    )
    check("마스킹 실패를 잡아낸다", verify.FLAG_RESIDUAL in bad.flags, bad.reason)

    # 7) 엑셀 산출 ------------------------------------------------------
    print("\n[7] 엑셀 산출")
    repl = {}
    for cell, sp in zip(cells, spans):
        repl[(cell.sheet, cell.row, cell.col_index)] = masking.apply_spans(cell.text, sp).text
    dst = tmp / "고객의소리_2026년04월_마스킹.xlsx"
    excel_io.write_masked(src, dst, repl)
    check("산출 파일이 생겼다", dst.is_file(), f"{dst.stat().st_size:,} bytes")

    out = load_workbook(dst, data_only=True)
    ws = out["접수현황"]
    check("원본 파일은 그대로다", load_workbook(src)["접수현황"]["G4"].value.find("85512") > 0)
    check("본문이 마스킹됐다", "[카드번호]" in str(ws["G4"].value))
    check("제목 열은 그대로 보존", "환불" in str(ws["F4"].value))
    check("건드리지 않은 열은 그대로다", str(ws["C4"].value) == "홈페이지")
    check("머리글은 그대로다", str(ws["G3"].value) == "QSTN_CN")
    check("1행 보고서 제목도 그대로다", "접수현황" in str(ws["A1"].value))
    check("다른 시트도 살아 있다", "통계" in out.sheetnames)
    out.close()

    # 8) 요약 -----------------------------------------------------------
    print("\n" + "─" * 60)
    if failures:
        print(f"실패 {len(failures)}건")
        for f in failures:
            print("  -", f)
        return 1
    print(f"전체 통과 · 셀 {len(cells)}개 · 탐지 {total}개")
    print(f"산출: {dst}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
