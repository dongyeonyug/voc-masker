import { test } from "node:test";
import assert from "node:assert/strict";
import {
  filterRows,
  overlapsMask,
  selectionOffsets,
  selectedReviewData,
  previewMask,
  originalSegments,
  reviewSlotWidths,
  dragDivider,
  rowLines,
  withRo,
} from "../src/reviewModel.js";

const rows = [
  {
    row: 2,
    cells: [
      { address: "A2", display: "안내" },
      { address: "B2", display: "[이름]", masked: true, manual: true },
    ],
  },
  {
    row: 13,
    cells: [
      { address: "A13", display: "회신", suspect: true, needs_review: true },
      { address: "B13", display: "ABC" },
    ],
  },
  {
    row: 2501,
    cells: [
      {
        address: "A2501",
        display: "검토 대기",
        needs_review: true,
        masked: true,
      },
    ],
  },
];

test("searches every displayed column without changing row coordinates or saved edits", () => {
  const saved = JSON.stringify(rows);
  assert.equal(filterRows(rows, "all", "이름")[0], rows[0]);
  assert.equal(filterRows(rows, "all", "abc")[0].row, 13);
  assert.equal(filterRows(rows, "all", "ABC")[0].cells[1].address, "B13");
  assert.equal(filterRows(rows, "manual", "")[0].cells[1].display, "[이름]");
  // 공백만 입력한 검색은 검색하지 않은 것과 같다
  assert.equal(filterRows(rows, "all", "   ").length, rows.length);
  assert.equal(filterRows(rows, "all", " abc ")[0].row, 13);
  assert.equal(filterRows(rows, "all", "").length, 3);
  assert.equal(JSON.stringify(rows), saved);
});

test("distinguishes completed, unresolved, and suspected cells", () => {
  assert.deepEqual(
    filterRows(rows, "masked", "").map((r) => r.row),
    [2],
  );
  assert.deepEqual(
    filterRows(rows, "review", "").map((r) => r.row),
    [13, 2501],
  );
  assert.deepEqual(
    filterRows(rows, "suspect", "").map((r) => r.row),
    [13],
  );
  assert.equal(filterRows(rows, "manual", "없는 검색어").length, 0);
});

test("maps forward or backward DOM ranges to Unicode code point offsets", () => {
  assert.deepEqual(selectionOffsets("😀 안내 ", "홍길동"), {
    start: 5,
    end: 8,
  });
  assert.deepEqual(selectionOffsets("가\n👨‍👩‍👧‍👦 ", "내용"), { start: 10, end: 12 });
});

test("filters original row numbers, coordinates, columns and detection types", () => {
  const source = [
    {
      row: 42,
      cells: [
        {
          col_key: "B",
          address: "B42",
          header: "민원내용",
          display: "가린 결과",
          pieces: [{ type: "phone", label: "전화번호" }],
        },
      ],
    },
  ];
  for (const query of ["42", "b42", "민원내용", "전화번호"])
    assert.equal(filterRows(source, "all", query).length, 1);
  assert.equal(filterRows(source, "all", "", "B", "phone").length, 1);
  assert.equal(filterRows(source, "all", "", "A", "phone").length, 0);
  assert.equal(filterRows(source, "all", "", "B", "name").length, 0);
});

test("shows only selected columns for the current file and sheet without shifting edit coordinates", () => {
  const columns = ["A", "B", "C", "D"].map((key, i) => ({
    col_key: key,
    col_index: i + 1,
    header: `Header ${key}`,
  }));
  const rows = [
    {
      row: 42,
      cells: columns.map((c) => ({
        ...c,
        address: `${c.col_key}42`,
        display: c.col_key,
      })),
    },
  ];
  const actions = [
    { file_idx: 0, sheet: "접수", col_key: "A", mode: "keep" },
    { file_idx: 0, sheet: "접수", col_key: "B", mode: "partial" },
    { file_idx: 0, sheet: "접수", col_key: "C", mode: "keep" },
    { file_idx: 0, sheet: "접수", col_key: "D", mode: "full" },
    { file_idx: 1, sheet: "접수", col_key: "A", mode: "full" },
    { file_idx: 0, sheet: "보조", col_key: "C", mode: "partial" },
  ];
  const selected = selectedReviewData(columns, rows, actions, 0, "접수");
  assert.deepEqual(
    selected.columns.map((c) => c.col_key),
    ["B", "D"],
  );
  assert.deepEqual(
    selected.rows[0].cells.map((c) => [c.address, c.col_index]),
    [
      ["B42", 2],
      ["D42", 4],
    ],
  );
  assert.equal(filterRows(selected.rows, "all", "Header A").length, 0);
  assert.deepEqual(
    selectedReviewData(columns, rows, actions, 0, "보조").columns.map(
      (c) => c.col_key,
    ),
    ["C"],
  );
  assert.equal(
    selectedReviewData(columns, rows, actions, 2, "접수").columns.length,
    0,
  );
  assert.equal(rows[0].cells.length, 4);
});

test("allows untouched text on either side of a mask and rejects overlapping ranges", () => {
  const pieces = [
    { kind: "text", text: "😀 안내 " },
    { kind: "mask", text: "[이름]" },
    { kind: "text", text: " 후속 내용" },
  ];
  assert.equal(overlapsMask(pieces, 0, 5), false);
  assert.equal(overlapsMask(pieces, 5, 6), true);
  assert.equal(overlapsMask(pieces, 2, 10), true);
  assert.equal(overlapsMask(pieces, 9, 12), false);
});

test("retains zero-detection columns and empty rows and supports all-columns view", () => {
  const columns = [
    { col_key: "A", header: "번호" },
    { col_key: "B", header: "본문" },
  ];
  const source = [
    {
      row: 2,
      cells: [
        { col_key: "A", address: "A2", display: "1" },
        { col_key: "B", address: "B2", display: "" },
      ],
    },
  ];
  const actions = [
    { file_idx: 0, sheet: "접수", col_key: "B", mode: "partial" },
  ];
  const selected = selectedReviewData(columns, source, actions, 0, "접수");
  assert.equal(selected.columns.length, 1);
  assert.equal(filterRows(selected.rows, "all", "").length, 1);
  assert.equal(
    selectedReviewData(columns, source, actions, 0, "접수", true).columns
      .length,
    2,
  );
});

test("draft preview uses Unicode offsets, preserves repeated existing masks and literal brackets", () => {
  const cell = {
    pieces: [
      { kind: "text", text: "😀 [공지] " },
      { kind: "mask", text: "[이름]", span_id: 42, label: "이름" },
      { kind: "text", text: "입니다. 김합성 김합성" },
    ],
  };
  const snapshot = JSON.stringify(cell);
  const result = previewMask(
    cell,
    { start: 14, end: 17, type: "name" },
    "이름",
  );
  assert.equal(result.pieces.filter((p) => p.kind === "mask").length, 2);
  assert.equal(result.pieces.find((p) => p.span_id === 42).text, "[이름]");
  assert.ok(result.pieces[0].text.includes("[공지]"));
  assert.equal(JSON.stringify(cell), snapshot);
  assert.equal(previewMask(cell, null, "이름"), cell);
});
test("body gets remaining space while short columns retain compact widths and user sizes persist", () => {
  const cols = [
    { col_key: "C", header: "성명" },
    { col_key: "D", header: "연락처" },
    { col_key: "E", header: "제목" },
    { col_key: "F", header: "본문" },
  ];
  const w = (...a) => reviewSlotWidths(cols, [], ...a).map((s) => s.width);
  assert.deepEqual(w(1360), [118, 160, 232, 706]);
  // 직접 정한 칸은 지키고, 남는 폭은 나머지가 채워 오른쪽이 비지 않는다
  const kept = w(1360, { F: 500 });
  assert.equal(kept[3], 500);
  assert.equal(Math.round(144 + kept.reduce((a, b) => a + b, 0)), 1360);
  assert.equal(w(900).at(-1), 360);
});
test("original and masked slots have independent widths", () => {
  const cols = [
    { col_key: "E", header: "제목" },
    { col_key: "F", header: "질문" },
  ];
  const keys = new Set(["E", "F"]);
  const slots = reviewSlotWidths(cols, [], 1360, {}, keys);
  assert.deepEqual(
    slots.map((s) => s.key),
    ["E:o", "E", "F:o", "F"],
  );
  assert.equal(Math.round(144 + slots.reduce((a, s) => a + s.width, 0)), 1360);
  const own = reviewSlotWidths(cols, [], 1360, { "F:o": 150, F: 500 }, keys);
  assert.equal(own[2].width, 150);
  assert.equal(own[3].width, 500);
  assert.equal(Math.round(144 + own.reduce((a, s) => a + s.width, 0)), 1360);
  // 좁은 화면에서는 늘리지 않는다
  assert.deepEqual(
    reviewSlotWidths(cols, [], 500).map((s) => s.width),
    [232, 145],
  );
});
test("a table fills the available width even when every column was resized", () => {
  const cols = [
    { col_key: "E", header: "제목" },
    { col_key: "F", header: "질문" },
  ];
  const slots = reviewSlotWidths(cols, [], 1360, { E: 200, F: 300 });
  assert.equal(Math.round(144 + slots.reduce((a, s) => a + s.width, 0)), 1360);
});
test("dragging a divider moves width between the two neighbours only", () => {
  const w = [200, 300, 400];
  // 오른쪽으로 끌면 왼쪽 칸이 커지고 오른쪽 칸이 줄어든다 — 합계 그대로
  assert.deepEqual(dragDivider(w, 0, 50), { 0: 250, 1: 250 });
  // 왼쪽으로 끌면 반대
  assert.deepEqual(dragDivider(w, 1, -100), { 1: 200, 2: 500 });
  // 마스킹 칸의 왼쪽 경계(= 앞 칸의 오른쪽 경계)를 왼쪽으로 끌면 마스킹 칸이 커진다
  const orig = dragDivider([360, 360], 0, -100);
  assert.deepEqual(orig, { 0: 260, 1: 460 });
  // 줄어드는 칸이 최소 너비에 닿으면 멈추고, 늘어나는 칸은 계속 커져 표가 길어진다
  assert.deepEqual(dragDivider([200, 100], 0, 80), { 0: 280, 1: 80 });
  assert.deepEqual(dragDivider([200, 100], 0, 1000), { 0: 1200, 1: 80 });
  // 왼쪽 칸이 최소 너비면 더 줄지 않고 오른쪽 칸도 커지지 않는다
  assert.deepEqual(dragDivider([80, 300], 0, -50), { 0: 80, 1: 300 });
  // 마지막 칸은 오른쪽 이웃이 없다
  assert.deepEqual(dragDivider([200, 300], 1, 40), { 1: 340 });
  assert.deepEqual(dragDivider([200, 300], 1, -40), { 1: 260 });
});
test("reading, auto masking, and human confirmation have distinct row filter states", () => {
  // required = 시스템이 애매하다고 본 칸. 그 칸만 미검토·확인함이 갈린다
  const source = [
    {
      row: 2,
      cells: [
        {
          editable: true,
          masked: true,
          required: true,
          confirmed: false,
          needs_review: false,
        },
      ],
    },
    {
      row: 3,
      cells: [
        { editable: true, required: true, confirmed: true },
        { editable: true, required: true, confirmed: false },
      ],
    },
    { row: 4, cells: [{ editable: true, required: true, confirmed: true }] },
    // 자동 처리: 확인 대상이 아니므로 미검토에도 확인함에도 들어가지 않는다
    { row: 5, cells: [{ editable: true, required: false, confirmed: false }] },
    // 확인 대상 칸과 자동 처리 칸이 섞인 행은 확인 대상 칸만 본다
    {
      row: 6,
      cells: [
        { editable: true, required: true, confirmed: true },
        { editable: true, required: false, confirmed: false },
      ],
    },
  ];
  assert.deepEqual(
    filterRows(source, "unreviewed", "").map((r) => r.row),
    [2, 3],
  );
  assert.deepEqual(
    filterRows(source, "confirmed", "").map((r) => r.row),
    [4, 6],
  );
  assert.deepEqual(filterRows(source, "attention", ""), []);
});

test("원문 나란히 보기는 마스킹 구간만 표시하고 이어 붙이면 원문과 같다", () => {
  const original = "😀 홍길동 님 연락 010-1234-5678 입니다";
  const pieces = [
    { kind: "text", text: "😀 ", start: 0 },
    { kind: "mask", text: "[이름]", label: "이름", start: 2, end: 5 },
    { kind: "text", text: " 님 연락 ", start: 5 },
    { kind: "mask", text: "[전화번호]", label: "전화번호", start: 11, end: 24 },
    { kind: "text", text: " 입니다", start: 24 },
  ];
  const segs = originalSegments(original, pieces);
  assert.equal(segs.map((s) => s.text).join(""), original);
  assert.deepEqual(
    segs.filter((s) => s.masked).map((s) => s.text),
    ["홍길동", "010-1234-5678"],
  );
});
test("원문 나란히 보기는 좌표가 어긋나면 표시를 건너뛰고 원문 전체를 보인다", () => {
  assert.deepEqual(
    originalSegments("가나다", [
      { kind: "mask", start: 2, end: 9, label: "x" },
    ]),
    [{ text: "가나다", masked: false }],
  );
  assert.deepEqual(originalSegments(undefined, []), []);
  assert.deepEqual(originalSegments("abc", [{ kind: "mask", label: "x" }]), [
    { text: "abc", masked: false },
  ]);
});

test("withRo picks 로/으로 by the final consonant of the label", () => {
  assert.equal(withRo("전화번호"), "전화번호로"); // 호: 받침 없음
  assert.equal(withRo("이름"), "이름으로"); // 름: 받침 ㅁ
  assert.equal(withRo("생년월일"), "생년월일로"); // 일: 받침 ㄹ
  assert.equal(withRo("이메일"), "이메일로");
  assert.equal(withRo("ID"), "ID(으)로"); // 한글이 아니면 (으)로
});

test("a row height shows whole text lines only", () => {
  assert.equal(rowLines(60), 1);
  assert.equal(rowLines(25 + 26 * 3), 3);
  assert.equal(rowLines(25 + 26 * 3 + 25), 3);
  assert.equal(rowLines(10), 1);
});
