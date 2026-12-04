export function selectedReviewData(
  columns,
  rows,
  actions,
  file,
  sheet,
  showAll = false,
) {
  const selected =
    actions?.length && !showAll
      ? new Set(
          actions
            .filter(
              (action) =>
                action.file_idx === file &&
                action.sheet === sheet &&
                ["full", "partial"].includes(action.mode),
            )
            .map((action) => action.col_key),
        )
      : new Set(columns.map((column) => column.col_key));
  const visibleColumns = columns.filter((column) =>
    selected.has(column.col_key),
  );
  const headers = new Map(
    visibleColumns.map((column) => [column.col_key, column.header]),
  );
  return {
    columns: visibleColumns,
    rows: rows.map((row) => ({
      ...row,
      cells: row.cells
        .filter((cell) => selected.has(cell.col_key))
        .map((cell) => ({ ...cell, header: headers.get(cell.col_key) || "" })),
    })),
  };
}

export function filterRows(rows, filter, query, column = "", type = "") {
  const search = query.trim().toLocaleLowerCase();
  return rows.filter((row) => {
    const matches =
      filter === "all" ||
      row.cells.some((cell) => {
        if (filter === "review" || filter === "attention")
          return cell.needs_review || cell.suspect;
        if (filter === "unreviewed")
          return cell.editable !== false && cell.required && !cell.confirmed;
        if (filter === "masked")
          return cell.masked && !cell.needs_review && !cell.suspect;
        return cell[filter];
      });
    const cells = row.cells.filter(
      (cell) => !column || cell.col_key === column,
    );
    if (
      filter === "confirmed" &&
      row.cells.some(
        (cell) => cell.editable !== false && cell.required && !cell.confirmed,
      )
    )
      return false;
    if (!search && !column && !type) return matches;
    return (
      matches &&
      cells.some(
        (cell) =>
          (!type || (cell.pieces || []).some((p) => p.type === type)) &&
          (!search ||
            String(row.row) === search ||
            cell.address.toLocaleLowerCase() === search ||
            (cell.header || "").toLocaleLowerCase().includes(search) ||
            (cell.pieces || []).some((p) =>
              (p.label || "").toLocaleLowerCase().includes(search),
            ) ||
            cell.display.toLocaleLowerCase().includes(search)),
      )
    );
  });
}

// Only the server's pieces identify masks. Literal brackets in user text remain plain text.
export function previewMask(cell, draft, label, style = "token") {
  if (!draft || draft.start == null) return cell;
  const before = [],
    after = [];
  let offset = 0;
  for (const p of cell.pieces) {
    const chars = Array.from(p.text),
      end = offset + chars.length;
    if (offset < draft.start)
      before.push({
        ...p,
        text: chars
          .slice(0, Math.min(chars.length, draft.start - offset))
          .join(""),
      });
    if (end > draft.end)
      after.push({
        ...p,
        text: chars.slice(Math.max(0, draft.end - offset)).join(""),
      });
    offset = end;
  }
  return {
    ...cell,
    pieces: [
      ...before,
      {
        kind: "mask",
        text:
          style === "block"
            ? "█".repeat(draft.end - draft.start)
            : `[${label}]`,
        label,
        origin: "user",
      },
      ...after,
    ],
  };
}

export const MIN_COL = 80;
export const MAX_COL = 1600;
export const MIN_ROW = 60;
export const MAX_ROW = 900;
export const LINE_HEIGHT = 26;
// 행 높이(px)에 들어가는 글 줄 수. 줄이 반쯤 잘려 보이지 않게 줄 단위로 자른다
export function rowLines(height) {
  return Math.max(1, Math.floor((height - 25) / LINE_HEIGHT));
}

// 표의 칸(slot)마다 너비를 따로 갖는다. 원문 나란히 보기에서는 열 하나가
// '원문' 칸과 '마스킹' 칸 두 개가 되고, 두 칸의 너비는 서로 독립이다.
// 칸 키: 마스킹(또는 원문 없는) 칸은 col_key, 원문 칸은 `${col_key}:o`
// compareKeys: 원문 칸이 하나 더 붙는 열의 col_key
export const originalKey = (colKey) => `${colKey}:o`;
export function reviewSlotWidths(
  columns,
  rows,
  available,
  overrides = {},
  compareKeys = new Set(),
) {
  const defaults = columns.map((c) => {
    const header = c.header || "",
      max = Math.max(
        0,
        ...rows
          .slice(0, 100)
          .map(
            (r) =>
              (r.cells.find((x) => x.col_key === c.col_key)?.display || "")
                .length,
          ),
      );
    if (/본문|내용|QSTN_CN|ANS_CN|content|body/i.test(header))
      return { long: true, width: 360 };
    if (/제목|SBJT|title/i.test(header)) return { width: 232 };
    if (/연락|전화|TEL|PHONE/i.test(header)) return { width: 160 };
    if (/성명|이름|신청인|NAME|_NM/i.test(header)) return { width: 118 };
    return {
      width: max > 100 ? 360 : max > 24 ? 232 : 145,
      long: max > 100,
    };
  });
  const slots = [];
  columns.forEach((c, i) => {
    if (compareKeys.has(c.col_key))
      slots.push({ key: originalKey(c.col_key), col_key: c.col_key, original: true, ...defaults[i] });
    slots.push({ key: c.col_key, col_key: c.col_key, original: false, ...defaults[i] });
  });
  const base = (s) => overrides[s.key] ?? s.width;
  // 표는 언제나 화면 오른쪽까지 꽉 찬다(남는 폭이 비어 보이지 않게).
  // 폭이 남으면 직접 조절하지 않은 긴 글 칸이, 없으면 직접 조절하지 않은 칸이, 그것도 없으면 모든 칸이 나눠 갖는다.
  // 모자라면 늘리지 않고 가로로 스크롤한다.
  const room = Math.max(0, available - 144) - slots.reduce((n, s) => n + base(s), 0);
  const out = new Map(slots.map((s) => [s.key, base(s)]));
  if (room > 0) {
    const free = (s) => overrides[s.key] === undefined;
    let flex = slots.filter((s) => s.long && free(s));
    if (!flex.length && !slots.some((s) => s.long)) flex = slots.filter(free);
    if (!flex.length) flex = slots.filter(free);
    if (flex.length) for (const s of flex) out.set(s.key, base(s) + room / flex.length);
    else {
      const total = slots.reduce((n, s) => n + base(s), 0) || 1;
      for (const s of slots) out.set(s.key, base(s) + (room * base(s)) / total);
    }
  }
  return slots.map((s) => ({ ...s, width: out.get(s.key) }));
}

// 경계선(칸 i 와 i+1 사이)을 dx 만큼 끌 때 바뀌는 칸의 너비를 돌려준다. {칸번호: 새 너비}
// - 오른쪽으로 끌면 왼쪽 칸이 커지고 오른쪽 칸이 줄어든다(표 전체 너비는 그대로)
// - 오른쪽 칸이 최소 너비에 닿으면 그다음부터는 표가 길어진다(가로 스크롤)
// - 왼쪽으로 끌면 왼쪽 칸이 줄고 오른쪽 칸이 그만큼 커진다
export function dragDivider(widths, i, dx) {
  const left = widths[i],
    hasRight = i + 1 < widths.length;
  if (dx >= 0) {
    const grow = Math.max(0, Math.min(dx, MAX_COL - left));
    const out = { [i]: left + grow };
    if (hasRight)
      out[i + 1] = widths[i + 1] - Math.max(0, Math.min(grow, widths[i + 1] - MIN_COL));
    return out;
  }
  const next = Math.max(MIN_COL, left + dx);
  const out = { [i]: next };
  if (hasRight) out[i + 1] = widths[i + 1] + (left - next);
  return out;
}

// 받침이 없거나 ㄹ이면 '로', 그 밖에는 '으로'. 한글이 아니면 '(으)로'.
export function withRo(text) {
  const last = String(text || "").trim().slice(-1);
  const code = last.charCodeAt(0) - 0xac00;
  if (!(code >= 0 && code < 11172)) return `${text}(으)로`;
  const final = code % 28;
  return `${text}${final === 0 || final === 8 ? "로" : "으로"}`;
}

export function selectionOffsets(before, selected) {
  const start = Array.from(before).length;
  return { start, end: start + Array.from(selected).length };
}

export function overlapsMask(pieces, start, end) {
  let offset = 0;
  return pieces.some((piece) => {
    const a = offset;
    offset += Array.from(piece.text).length;
    return piece.kind === "mask" && start < offset && end > a;
  });
}

// 원문을 마스킹된 구간 기준으로 쪼갠다(원문 나란히 보기에서 가려진 단어를 표시하기 위해).
// 서버 좌표는 파이썬 문자(코드포인트) 기준이라 자바스크립트 문자열 인덱스로 자르지 않는다.
export function originalSegments(original, pieces) {
  const chars = Array.from(original || "");
  const out = [];
  let cursor = 0;
  for (const p of pieces || []) {
    if (
      p.kind !== "mask" ||
      !Number.isInteger(p.start) ||
      !Number.isInteger(p.end)
    )
      continue;
    if (p.start < cursor || p.end > chars.length || p.end <= p.start) continue;
    if (p.start > cursor)
      out.push({ text: chars.slice(cursor, p.start).join(""), masked: false });
    out.push({
      text: chars.slice(p.start, p.end).join(""),
      masked: true,
      label: p.label,
    });
    cursor = p.end;
  }
  if (cursor < chars.length)
    out.push({ text: chars.slice(cursor).join(""), masked: false });
  return out;
}
