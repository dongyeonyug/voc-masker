"""같은 양식 파일을 묶어 열 판정을 한 번만 한다.

왜 필요한가
 1) **일관성** — 파일마다 따로 판정하면 같은 양식인데 결과가 달라질 수 있다.
    3월 파일에 민원이 8건뿐이면 표본이 모자라 본문 열이 '건너뜀' 으로 판정되고,
    같은 양식의 1월 파일은 처리된다. 조용히 일어나고 아무도 모른다.
 2) **판정 정확도** — 표본을 합치면 적은 파일도 제대로 판정된다.
 3) **확인 노동** — 12개월분을 넣으면 똑같은 판정 표를 12번 넘겨봐야 한다.
    양식 수만큼으로 줄어든다.

묶는 기준은 머리글 서명이다. 통합 다운로드가 쓰는 기준과 같다.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from .column_profile import SAMPLE_SIZE, ColumnProfile, profile_column
from .excel_io import WorkbookPlan

log = logging.getLogger(__name__)

#: 그룹 표본 상한. 파일이 많아도 메모리가 늘지 않게 한다
GROUP_SAMPLE_CAP = SAMPLE_SIZE * 3


@dataclass
class GroupMember:
    file_idx: int
    file_name: str
    sheet: str
    rows: int

    def to_dict(self) -> dict:
        return {
            "file_idx": self.file_idx,
            "file": self.file_name,
            "sheet": self.sheet,
            "rows": self.rows,
        }


@dataclass
class FormGroup:
    """같은 머리글을 가진 (파일, 시트) 묶음 = 하나의 양식."""

    gid: str
    signature: tuple[str, ...]
    header_row: int | None
    members: list[GroupMember] = field(default_factory=list)
    columns: list[ColumnProfile] = field(default_factory=list)

    @property
    def rows(self) -> int:
        return sum(m.rows for m in self.members)

    @property
    def target_count(self) -> int:
        return sum(1 for c in self.columns if c.verdict == "freetext")

    @property
    def label(self) -> str:
        """사람이 읽을 양식 이름."""
        if self.signature and self.signature[0] == "__nohdr__":
            return f"머리글 없음 · 열 {self.signature[1]}개"
        head = [h for h in self.signature if h][:4]
        return " · ".join(head) if head else "이름 없는 양식"

    def to_dict(self) -> dict:
        return {
            "gid": self.gid,
            "label": self.label,
            "header_row": self.header_row,
            "rows": self.rows,
            "file_count": len({m.file_idx for m in self.members}),
            "members": [m.to_dict() for m in self.members],
            "columns": [c.to_dict() for c in self.columns],
            "target_count": self.target_count,
        }


def build_groups(
    plans: dict[int, WorkbookPlan], names: dict[int, str]
) -> list[FormGroup]:
    """모든 파일의 계획을 받아 양식별로 묶고, 합친 표본으로 다시 판정한다."""
    buckets: dict[tuple[str, ...], list[tuple[int, str, object]]] = {}
    order: list[tuple[str, ...]] = []

    for file_idx, plan in sorted(plans.items()):
        if not plan or not plan.ok:
            continue
        for sheet_plan in plan.sheets:
            sig = sheet_plan.signature
            if sig not in buckets:
                buckets[sig] = []
                order.append(sig)
            buckets[sig].append((file_idx, names.get(file_idx, "?"), sheet_plan))

    groups: list[FormGroup] = []
    for n, sig in enumerate(order, start=1):
        items = buckets[sig]
        first = items[0][2]
        group = FormGroup(gid=f"g{n}", signature=sig, header_row=first.header_row)
        for file_idx, name, sheet_plan in items:
            group.members.append(
                GroupMember(file_idx, name, sheet_plan.sheet, sheet_plan.rows)
            )
        group.columns = _profile_pooled(items)
        for col in group.columns:
            col.group = group.gid
        groups.append(group)

        if len(items) > 1:
            log.info(
                "양식 %s: 파일 %d개를 묶어 한 번 판정 (%s)",
                group.gid, len(items), group.label[:40],
            )
    return groups


def _profile_pooled(items: list[tuple[int, str, object]]) -> list[ColumnProfile]:
    """그룹에 속한 시트들의 표본을 열 번호별로 합쳐 다시 판정한다."""
    pooled: dict[int, list] = {}
    headers: dict[int, str] = {}
    keys: dict[int, str] = {}

    for _, _, sheet_plan in items:
        for col in sheet_plan.columns:
            keys.setdefault(col.col_index, col.col_key)
            if col.header_guess and col.col_index not in headers:
                headers[col.col_index] = col.header_guess
        for idx, values in sheet_plan.samples.items():
            bucket = pooled.setdefault(idx, [])
            if len(bucket) < GROUP_SAMPLE_CAP:
                bucket.extend(values[: GROUP_SAMPLE_CAP - len(bucket)])

    out: list[ColumnProfile] = []
    for idx in sorted(pooled):
        p = profile_column(
            keys.get(idx, _letter(idx)), idx, pooled[idx],
            header_guess=headers.get(idx, ""),
        )
        if len(items) > 1:
            p.flags.append("pooled")
            p.reason = f"{p.reason} (파일 {len(items)}개 표본 합산)"
        out.append(p)
    return out


def apply_groups(plans: dict[int, WorkbookPlan], groups: list[FormGroup]) -> None:
    """그룹 판정을 각 파일의 열 판정에 덮어쓴다.

    이걸 해야 같은 양식 파일이 반드시 같게 처리된다.
    """
    by_member: dict[tuple[int, str], FormGroup] = {}
    for g in groups:
        for m in g.members:
            by_member[(m.file_idx, m.sheet)] = g

    for file_idx, plan in plans.items():
        if not plan or not plan.ok:
            continue
        for sheet_plan in plan.sheets:
            group = by_member.get((file_idx, sheet_plan.sheet))
            if not group:
                continue
            decided = {c.col_index: c for c in group.columns}
            for col in sheet_plan.columns:
                src = decided.get(col.col_index)
                if not src:
                    continue
                col.verdict = src.verdict
                col.reason = src.reason
                col.structured_pii = src.structured_pii
                col.avg_len = src.avg_len
                col.max_len = src.max_len
                col.distinct_ratio = src.distinct_ratio
                col.numeric_ratio = src.numeric_ratio
                col.flags = list(src.flags)
                col.group = group.gid
            # 표본은 더 필요 없다. 파일이 많으면 메모리를 먹는다
            sheet_plan.samples = {}


def override_map(
    groups: list[FormGroup], overrides: list[dict]
) -> dict[tuple[int, str, str], str]:
    """사람이 양식 단위로 바꾼 판정을 (파일, 시트, 열) 단위로 펼친다.

    확인 화면은 양식 하나만 보여주고, 그 결정이 그 양식의 모든 파일에 적용된다.
    """
    by_gid = {g.gid: g for g in groups}
    out: dict[tuple[int, str, str], str] = {}

    for item in overrides:
        verdict = str(item.get("verdict") or "")
        col_key = str(item.get("col_key") or "")
        gid = item.get("group") or item.get("gid")
        if gid:
            group = by_gid.get(str(gid))
            if not group:
                continue
            for m in group.members:
                out[(m.file_idx, m.sheet, col_key)] = verdict
        else:
            # 예전 형태 (파일 단위). 명령줄이나 외부 호출 호환용
            out[(int(item["file_idx"]), str(item["sheet"]), col_key)] = verdict
    return out


def _letter(index: int) -> str:
    from openpyxl.utils import get_column_letter

    return get_column_letter(index)
