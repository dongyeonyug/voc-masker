"""명령줄로 엑셀 하나를 마스킹한다. 프론트 빌드 없이 바로 확인하는 용도.

사용법
    python mask_cli.py 민원.xlsx
    python mask_cli.py 민원.xlsx -o 결과.xlsx
    python mask_cli.py 민원.xlsx --style block     # [전화번호] 대신 ███
    python mask_cli.py 민원.xlsx --dry             # 판정·탐지만 보고 파일은 안 만듦
    python mask_cli.py 민원.xlsx --show 5          # 마스킹 전후를 5건 보여줌

원본 파일은 수정하지 않는다. 결과는 새 파일로 저장한다.
"""
from __future__ import annotations

import argparse
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.core import excel_io, masking, verify
from app.core.column_profile import VERDICT_FREETEXT
from app.engines.base import PII_LABELS, sanitize
from app.engines.registry import Registry

LINE = "─" * 66


def main() -> int:
    ap = argparse.ArgumentParser(description="민원 엑셀 개인정보 마스킹 (명령줄)")
    ap.add_argument("input", help="엑셀 파일 (.xlsx)")
    ap.add_argument("-o", "--output", help="결과 파일 경로 (기본: 원본이름_마스킹.xlsx)")
    ap.add_argument("--style", choices=["token", "block"], default="token")
    ap.add_argument("--engine", default="", help="엔진 이름 (기본: 등록된 것 중 하나)")
    ap.add_argument("--models", default="", help="models 폴더 경로")
    ap.add_argument("--sheet", action="append", help="처리할 시트 (여러 번 지정 가능)")
    ap.add_argument("--dry", action="store_true", help="파일을 만들지 않고 결과만 본다")
    ap.add_argument("--show", type=int, default=3, help="마스킹 전후를 보여줄 건수")
    args = ap.parse_args()

    src = Path(args.input).expanduser().resolve()
    if not src.is_file():
        print(f"파일이 없습니다: {src}")
        return 1

    # 1) 엔진 ----------------------------------------------------------
    models_dir = Path(args.models).expanduser() if args.models else Path(__file__).resolve().parents[1] / "models"
    registry = Registry(models_dir)
    registry.scan()
    entry = registry.get(args.engine or None)
    if not entry.ok:
        print(f"엔진을 쓸 수 없습니다: {entry.name} — {entry.error}")
        return 1
    engine = entry.load()
    engine.warmup()

    print(f"\n{LINE}")
    print(f"파일   {src.name}")
    print(f"엔진   {engine.name} {engine.version}  (유형 {len(engine.types)}종)")
    if entry.adapter == "regex_only":
        print("       ⚠ 더미 엔진입니다. 이름·주소는 잡지 못합니다")
    print(LINE)

    # 2) 열 판정 -------------------------------------------------------
    plan = excel_io.plan_workbook(src, sheets=args.sheet)
    if not plan.ok:
        print(f"\n읽을 수 없습니다: {plan.error}")
        return 1

    warnings: list[str] = []
    for sheet in plan.sheets:
        print(f"\n[시트] {sheet.sheet} — {sheet.rows}행, 머리글 {sheet.header_row or '없음'}행")
        for c in sheet.columns:
            mark = "처리" if c.verdict == VERDICT_FREETEXT else "건너뜀"
            name = (c.header_guess or "")[:14]
            print(f"   {c.col_key:>2}  {name:<16} 평균 {c.avg_len:6.1f}자  "
                  f"고유 {c.distinct_ratio:4.2f}   {mark:<6} {c.reason}")
            if c.structured_pii:
                warnings.append(
                    f"{sheet.sheet} {c.col_key}열"
                    f"{f' ({c.header_guess})' if c.header_guess else ''}"
                    f" — {PII_LABELS.get(c.structured_pii, c.structured_pii)} 열로 보입니다"
                )

    if not any(s.target_columns for s in plan.sheets):
        print("\n자유 텍스트 열을 찾지 못했습니다. 제목·본문이 들어 있는 엑셀인지 확인해주세요.")
        return 1

    # 3) 탐지 ----------------------------------------------------------
    cells = excel_io.read_cells(src, plan)
    print(f"\n{LINE}\n{len(cells):,}칸을 검사합니다…")

    t0 = time.time()
    all_spans: list[list] = []
    BATCH = 16
    for i in range(0, len(cells), BATCH):
        chunk = cells[i:i + BATCH]
        texts = [c.text for c in chunk]
        raw = engine.detect(texts)
        all_spans.extend(sanitize(texts, raw, engine.types, engine_name=engine.name))
        if len(cells) > 200 and (i // BATCH) % 10 == 0:
            done = min(i + BATCH, len(cells))
            print(f"   {done:,}/{len(cells):,} ({done / len(cells):.0%})", end="\r", flush=True)
    elapsed = time.time() - t0

    # 4) 치환·재검사 ---------------------------------------------------
    counts: Counter[str] = Counter()
    flagged: list[tuple] = []
    repl: dict[tuple[str, int, int], str] = {}
    total_chars = masked_chars = 0

    for cell, spans in zip(cells, all_spans):
        res = masking.apply_spans(cell.text, spans, style=args.style)
        repl[(cell.sheet, cell.row, cell.col_index)] = res.text
        counts.update(s.type for s in spans)
        total_chars += len(cell.text)
        masked_chars += res.masked_chars
        v = verify.verify_cell(
            cell.text, res.text,
            span_count=len(spans),
            damage_ratio=res.damage_ratio,
            span_scores=[(s.type, s.score) for s in spans],
            review_below=getattr(engine, "review_below", None),
        )
        if v.needs_review:
            flagged.append((cell, v))

    found = sum(counts.values())
    print(f"\n{LINE}")
    print(f"탐지   {found:,}개 · {elapsed:.1f}초 "
          f"({elapsed / max(1, len(cells)) * 1000:.0f}ms/칸)")
    print(f"가린 글자  {masked_chars:,} / {total_chars:,}자 "
          f"({masked_chars / max(1, total_chars):.2%})")

    if counts:
        print("\n유형별")
        for typ, n in counts.most_common():
            bar = "■" * max(1, round(n / max(counts.values()) * 28))
            print(f"   {PII_LABELS.get(typ, typ):<14} {n:>5}  {bar}")

    # 5) 미처리 열 경고 ------------------------------------------------
    if warnings:
        print(f"\n{LINE}\n⚠ 처리하지 않은 열이 {len(warnings)}개 있습니다")
        for w in warnings:
            print(f"   · {w}")
        print("   칸이 정해진 개인정보 열입니다. 외부로 보내실 경우 엑셀에서 먼저 삭제하세요.")

    # 6) 검수 권장 -----------------------------------------------------
    if flagged:
        by_reason = Counter(v.reason for _, v in flagged if v.reason)
        print(f"\n{LINE}\n검수 권장 {len(flagged):,}칸")
        for reason, n in by_reason.most_common(6):
            print(f"   {n:>5}  {reason}")

    # 7) 예시 ----------------------------------------------------------
    if args.show > 0:
        samples = [(c, s) for c, s in zip(cells, all_spans) if s][: args.show]
        if samples:
            print(f"\n{LINE}\n마스킹 전후 ({len(samples)}건)")
            for cell, spans in samples:
                after = masking.apply_spans(cell.text, spans, style=args.style).text
                print(f"\n  [{cell.sheet} {cell.col_key}{cell.row}]")
                print(f"  전 │ {_cut(cell.text)}")
                print(f"  후 │ {_cut(after)}")

    # 8) 저장 ----------------------------------------------------------
    if args.dry:
        print(f"\n{LINE}\n--dry 이므로 파일을 만들지 않았습니다.")
        return 0

    dst = Path(args.output).expanduser() if args.output else src.with_name(f"{src.stem}_마스킹.xlsx")
    excel_io.write_masked(src, dst, repl)
    print(f"\n{LINE}")
    print(f"저장   {dst}")
    print(f"원본   {src}  (변경되지 않았습니다)")
    return 0


def _cut(text: str, width: int = 150) -> str:
    one = " ".join(text.split())
    return one if len(one) <= width else one[:width] + " …"


if __name__ == "__main__":
    raise SystemExit(main())
