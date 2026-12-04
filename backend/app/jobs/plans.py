"""업로드 → 열 판정 미리보기 → 사람이 조정 → 실행.

자동 판정은 90%를 맞히는 편의 기능이고, 나머지 10%에서 조용히 틀리지 않게 하는 게
설계의 내용이다. 그래서 실행 전에 판정 결과를 보여주고 사람이 바꿀 수 있게 한다.
담당자 엑셀 양식이 예상과 다를 때 재빌드 없이 넘어갈 수 있다.
"""
from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from ..core import excel_io, grouping
from ..core.column_policy import form_mismatch, group_recommendations

PLAN_TTL = timedelta(hours=6)


@dataclass
class PlanFile:
    idx: int
    path: Path
    name: str
    plan: excel_io.WorkbookPlan | None = None

    def to_dict(self) -> dict:
        if not self.plan or not self.plan.ok:
            return {
                "idx": self.idx,
                "name": self.name,
                "ok": False,
                "error": self.plan.error if self.plan else "읽지 못했습니다",
                "sheets": [],
            }
        return {
            "idx": self.idx,
            "name": self.name,
            "ok": True,
            "error": None,
            "sheets": [
                {
                    "sheet": sp.sheet,
                    "rows": sp.rows,
                    "header_row": sp.header_row,
                    "columns": [c.to_dict() for c in sp.columns],
                    "target_count": len(sp.target_columns),
                }
                for sp in self.plan.sheets
            ],
        }


@dataclass
class Plan:
    id: str
    created_at: datetime
    files: list[PlanFile] = field(default_factory=list)
    #: 양식 그룹 — 머리글이 같은 파일을 묶은 것. 확인 화면은 이 단위로 보여준다
    groups: list = field(default_factory=list)

    @property
    def warnings(self) -> list[dict]:
        """정형 개인정보로 보이는 열. 양식 단위로 한 번씩만 알린다."""
        out = []
        for g in self.groups:
            for col in g.columns:
                if col.structured_pii:
                    out.append(
                        {
                            "group": g.gid,
                            "label": g.label,
                            "files": len({m.file_idx for m in g.members}),
                            "col_key": col.col_key,
                            "header_guess": col.header_guess,
                            "structured_pii": col.structured_pii,
                        }
                    )
        return out

    @property
    def total_cells(self) -> int:
        n = 0
        for f in self.files:
            if f.plan and f.plan.ok:
                n += f.plan.total_cells
        return n

    def to_dict(self) -> dict:
        return {
            "plan_id": self.id,
            "created_at": self.created_at.isoformat(),
            # 확인 화면은 양식 단위로 본다. 같은 양식 12개월분을 넣어도 표가 하나다
            # form_mismatch: 고정 양식(제목·질문)을 찾지 못해 기존 자동 판정으로 추천했다
            "groups": [{**g.to_dict(), "form_mismatch": form_mismatch(g),
                        "columns": [{**c.to_dict(), **recs[c.col_key]} for c in g.columns]}
                       for g in self.groups for recs in [group_recommendations(g)]],
            "files": [f.to_dict() for f in self.files],
            "warnings": self.warnings,
            "estimated_cells": self.total_cells,
        }


class PlanStore:
    def __init__(self) -> None:
        self._plans: dict[str, Plan] = {}
        self._lock = threading.Lock()

    def create(self, files: list[tuple[Path, str]]) -> Plan:
        plan = Plan(id=uuid.uuid4().hex[:12], created_at=datetime.now())
        for i, (path, name) in enumerate(files):
            pf = PlanFile(idx=i, path=path, name=name)
            pf.plan = excel_io.plan_workbook(path)
            plan.files.append(pf)

        # 같은 양식끼리 묶어 한 번만 판정하고 전원에게 적용한다.
        # 파일마다 따로 판정하면 표본 수 차이로 결과가 달라질 수 있다.
        plans = {f.idx: f.plan for f in plan.files if f.plan}
        names = {f.idx: f.name for f in plan.files}
        plan.groups = grouping.build_groups(plans, names)
        grouping.apply_groups(plans, plan.groups)

        with self._lock:
            self._sweep()
            self._plans[plan.id] = plan
        return plan

    def get(self, plan_id: str) -> Plan | None:
        with self._lock:
            return self._plans.get(plan_id)

    def _sweep(self) -> None:
        cutoff = datetime.now() - PLAN_TTL
        for key in [k for k, v in self._plans.items() if v.created_at < cutoff]:
            self._plans.pop(key, None)
