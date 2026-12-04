"""M6 검증 — 같은 양식 묶음 판정 · 검수 목록의 파일 구분.

이 두 가지가 동시에 맞아야 파일을 여러 개 넣는 게 실제로 쓸 수 있다.

 [1] 같은 양식인데 결과가 달라지지 않는가
     12개월분을 넣으면 어떤 달은 민원이 4건뿐이다. 파일마다 따로 판정하면
     표본이 모자라 그 달의 본문 열만 '건너뜀' 이 되고, 조용히 안 가려진 채로 나간다.
     머리글이 같은 파일의 표본을 합쳐 한 번만 판정하면 이런 일이 없다.

 [2] 검수 화면에서 어느 파일의 칸인지 알 수 있는가
     목록에 파일명이 없으면 100건을 넘겨보면서 지금 어느 파일을 보는지 알 수 없다.
     파일로 좁히면 ← → 도 그 파일 안에서만 움직여야 한다.

실행:  cd backend && python -m tests.test_m6
"""
from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openpyxl import Workbook

from app import config
from app.core import excel_io, grouping
from app.core.column_profile import VERDICT_FREETEXT, VERDICT_SKIP
from app.engines import regex_only
from app.jobs.review import ReviewService
from app.jobs.runner import JobRunner
from app.store import models

PASS, FAIL = "  ✓", "  ✗"
failures: list[str] = []

HEAD_A = ["민원번호", "제목", "본문"]
HEAD_B = ["접수번호", "내용", "처리부서"]


def check(label: str, cond: bool, detail: str = "") -> None:
    print((PASS if cond else FAIL), label, ("— " + detail if detail else ""))
    if not cond:
        failures.append(label)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="m6_"))

    big = _form(tmp / "같은양식_01월.xlsx", HEAD_A, 24, seed=100)
    tiny = _form(tmp / "같은양식_02월.xlsx", HEAD_A, 4, seed=400)   # 표본 부족
    other = _form(tmp / "다른양식_타부서.xlsx", HEAD_B, 14, seed=700)

    # 1) 파일 혼자서는 판정이 갈린다 -------------------------------------
    print("\n[1] 파일 혼자 판정하면 같은 양식인데 결과가 다르다")
    solo_big = excel_io.plan_workbook(big)
    solo_tiny = excel_io.plan_workbook(tiny)
    v_big = _verdict(solo_big, "C")
    v_tiny = _verdict(solo_tiny, "C")
    check("24행 파일의 본문 열은 처리", v_big == VERDICT_FREETEXT, v_big)
    check("4행 파일의 본문 열은 건너뜀 (표본 부족)", v_tiny == VERDICT_SKIP, v_tiny)
    check("그래서 같은 양식인데 판정이 갈린다", v_big != v_tiny)
    check(
        "서명은 같다",
        solo_big.sheets[0].signature == solo_tiny.sheets[0].signature,
        str(solo_big.sheets[0].signature),
    )

    # 2) 묶어서 판정하면 통일된다 ----------------------------------------
    print("\n[2] 머리글이 같은 파일을 묶어 한 번만 판정한다")
    plans = {
        0: excel_io.plan_workbook(big),
        1: excel_io.plan_workbook(tiny),
        2: excel_io.plan_workbook(other),
    }
    names = {0: big.name, 1: tiny.name, 2: other.name}
    groups = grouping.build_groups(plans, names)

    check("양식 2종으로 묶였다", len(groups) == 2, f"{len(groups)}종")
    g1 = groups[0]
    check("1번 양식에 파일 2개가 들어갔다", len({m.file_idx for m in g1.members}) == 2,
          str([m.file_name for m in g1.members]))
    check("2번 양식은 파일 1개", len(groups[1].members) == 1)
    check("양식 이름이 머리글로 만들어진다", "민원번호" in g1.label, g1.label)

    pooled = next(c for c in g1.columns if c.col_key == "C")
    check("합친 표본으로는 처리로 판정된다", pooled.verdict == VERDICT_FREETEXT, pooled.verdict)
    check("표본을 합쳤다고 표시된다", "pooled" in pooled.flags, str(pooled.flags))
    check("근거에 파일 수가 적힌다", "파일 2개" in pooled.reason, pooled.reason)

    grouping.apply_groups(plans, groups)
    check("4행 파일도 처리로 바뀌었다", _verdict(plans[1], "C") == VERDICT_FREETEXT,
          _verdict(plans[1], "C"))
    check("양식 번호가 열에 기록된다",
          _col(plans[1], "C").group == g1.gid, str(_col(plans[1], "C").group))
    check("판정을 통일한 뒤 표본은 비운다",
          all(not sp.samples for p in plans.values() for sp in p.sheets))

    # 3) 양식 단위 변경이 소속 파일 전체로 퍼진다 ------------------------
    print("\n[3] 확인 화면에서 한 번 바꾸면 그 양식의 모든 파일에 적용된다")
    expanded = grouping.override_map(groups, [{"group": g1.gid, "col_key": "B", "verdict": "skip"}])
    check("파일 2개 × 시트 1개 = 2건으로 펼쳐졌다", len(expanded) == 2, str(expanded))
    check("두 파일 모두 포함된다", {k[0] for k in expanded} == {0, 1}, str(sorted(expanded)))
    check("다른 양식은 건드리지 않는다", all(k[0] != 2 for k in expanded))

    legacy = grouping.override_map(
        groups, [{"file_idx": 2, "sheet": "접수", "col_key": "B", "verdict": "freetext"}]
    )
    check("파일 단위 예전 형태도 받는다", legacy == {(2, "접수", "B"): "freetext"}, str(legacy))

    # 4) 실제 작업 — 검수 목록의 파일 구분 -------------------------------
    print("\n[4] 검수 목록에서 파일을 구분하고 좁힐 수 있다")
    paths = config.Paths()
    paths.data = tmp / "data"
    paths.uploads, paths.work = paths.data / "uploads", paths.data / "work"
    paths.outputs, paths.app_db = paths.data / "outputs", paths.data / "app.db"
    paths.ensure()
    session = models.make_session_factory(f"sqlite:///{paths.app_db}")

    engine = regex_only.Engine()
    runner = JobRunner(paths, session, lambda n: engine)
    review = ReviewService(paths, runner)

    job = runner.create([(big, big.name), (tiny, tiny.name), (other, other.name)])
    deadline = time.time() + 90
    while job.status == "running" and time.time() < deadline:
        time.sleep(0.2)
    check("작업이 완료됐다", job.status == "done", job.error or job.status)

    snap = job.snapshot()
    check("작업 요약에 양식 2종이 보인다", len(snap["form_groups"]) == 2,
          str([g["label"][:16] for g in snap["form_groups"]]))

    # 4행 파일도 처리됐는지 — 묶음 판정이 실제 산출까지 이어졌는지 본다
    tiny_slot = next(f for f in job.files if f.name == tiny.name)
    check("4행 파일이 건너뛰어지지 않았다", tiny_slot.status == "done",
          f"{tiny_slot.status} / {tiny_slot.error}")

    summary = review.summary(job.id)
    check("요약에 파일별 집계가 있다", len(summary["files"]) == 3, str(len(summary["files"])))
    check("집계에 파일명이 들어 있다",
          all(f["file"] for f in summary["files"]), str(summary["files"]))

    all_rows = review.list_rows(job.id, limit=500)
    all_cells = [cell for row in all_rows for cell in row["cells"]]
    check("목록의 모든 행에 파일명이 있다", all(row.get("file") for row in all_rows))
    check("세 파일이 다 섞여 있다", len({row["file"] for row in all_rows}) == 3,
          str(sorted({row["file"] for row in all_rows})))

    want = next(f for f in summary["files"] if f["file"] == tiny.name)
    only_rows = review.list_rows(job.id, file_idx=want["file_idx"], limit=500)
    only = [cell for row in only_rows for cell in row["cells"]]
    check("파일로 좁히면 그 파일만 나온다", {row["file"] for row in only_rows} == {tiny.name},
          str({row["file"] for row in only_rows}))
    check("좁힌 건수가 집계와 맞다", len(only) == want["total"],
          f"{len(only)} vs {want['total']}")

    # ← → 이동도 그 파일 안에서만
    ids = [c["id"] for c in only]
    d_last = review.detail(job.id, ids[-1], flag="all", file_idx=want["file_idx"])
    check("좁힌 파일의 마지막 칸에서 '다음'이 없다", d_last["next"] is None, str(d_last["next"]))
    d_first = review.detail(job.id, ids[0], flag="all", file_idx=want["file_idx"])
    check("좁힌 파일의 첫 칸에서 '이전'이 없다", d_first["prev"] is None, str(d_first["prev"]))
    d_open = review.detail(job.id, ids[-1], flag="all")
    check("좁히지 않으면 다음 파일로 넘어간다", d_open["next"] is not None)

    print("\n" + "─" * 62)
    if failures:
        print(f"실패 {len(failures)}건")
        for f in failures:
            print("  -", f)
        return 1
    print("전체 통과")
    print(f"산출물: {tmp}")
    return 0


def _col(plan: excel_io.WorkbookPlan, key: str):
    return next(c for c in plan.sheets[0].columns if c.col_key == key)


def _verdict(plan: excel_io.WorkbookPlan, key: str) -> str:
    return _col(plan, key).verdict


def _form(path: Path, head: list[str], rows: int, *, seed: int) -> Path:
    """실험용 민원 엑셀. 개인정보는 실제로 존재할 수 없는 값만 쓴다.

    폐지된 식별번호(011·016·019)와 example.com 만 사용한다.
    """
    wb = Workbook()
    ws = wb.active
    ws.title = "접수"
    for i, h in enumerate(head, start=1):
        ws.cell(row=1, column=i, value=h)
    for n in range(rows):
        r = n + 2
        num = seed + n
        ws.cell(row=r, column=1, value=f"2026-{num:05d}")
        ws.cell(
            row=r, column=2,
            value=f"{num}호 열차 지연 관련 문의입니다 (연락처 011-{num:04d}-{num % 10000:04d})",
        )
        ws.cell(
            row=r, column=3,
            value=(
                f"안녕하세요. 지난주 {num % 28 + 1}일에 이용한 열차가 지연되어 환승을 놓쳤습니다. "
                f"답변은 user{num}@example.com 으로 주시고, 급하면 016-{num:04d}-{num % 10000:04d} "
                f"로 연락 부탁드립니다. 승차권은 환불받지 못한 상태입니다. 확인해 주세요."
            ),
        )
    wb.save(path)
    return path


if __name__ == "__main__":
    raise SystemExit(main())
