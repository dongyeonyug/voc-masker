import {
  Fragment,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { api } from "./api";
import { columnName } from "./columnLabels";
import {
  filterRows,
  overlapsMask,
  selectionOffsets,
  selectedReviewData,
  originalSegments,
  reviewSlotWidths,
  dragDivider,
  originalKey,
  rowLines,
  withRo,
  MIN_ROW,
  MAX_ROW,
} from "./reviewModel";
import {
  ColumnsIcon,
  HistoryIcon,
  PencilIcon,
  ResetSizeIcon,
  SearchIcon,
} from "./components/Icons";
const FILTERS = [
  ["all", "전체"],
  ["attention", "확인 필요"],
];
const SIZE = 100;
const LINE_STEP = 26;
const defaults = () => ({
  filter: "all",
  query: "",
  column: "",
  piiType: "",
  page: 0,
  showAll: false,
  widths: {},
  rowHeights: {},
  rowHeightAll: 0,
  areaHeight: 0,
  scrollTop: 0,
  scrollLeft: 0,
  extra: false,
  history: false,
});
export function Pieces({ cell, onPick, picked }) {
  return cell.pieces.map((p, i) =>
    p.kind === "mask" ? (
      <mark
        key={i}
        className={
          picked && picked.span_id === p.span_id ? "picked" : undefined
        }
        onClick={onPick ? () => onPick(p) : undefined}
        title={`${p.label} · ${p.origin === "user" ? "수동" : "자동"} 마스킹`}
      >
        {p.text}
      </mark>
    ) : (
      <span key={i}>{p.text}</span>
    ),
  );
}
export default function Review({
  job,
  visible = true,
  stateRef,
  guardRef,
  onEdited,
  onEditing,
  onDownload,
}) {
  const cache = useRef(stateRef?.current || {});
  if (!cache.current.locations) cache.current.locations = {};
  const [location, setLocation] = useState(
    cache.current.location || { file: job.files[0]?.idx ?? 0, sheet: "" },
  );
  const { file, sheet } = location;
  const key = `${file}|${sheet}`;
  const [view, setView] = useState(cache.current.locations[key] || defaults());
  const [data, setData] = useState(null),
    [loading, setLoading] = useState(true);
  const [refreshError, setRefreshError] = useState(false);
  const [active, setActive] = useState(null),
    [selection, setSelection] = useState(null),
    [picked, setPicked] = useState(null);
  // 새로 가릴 때의 유형. 마지막으로 고른 값을 기억한다
  const [addType, setAddType] = useState("name"),
    [jump, setJump] = useState(null),
    [flash, setFlash] = useState(0),
    [toast, setToast] = useState(null);
  const [types, setTypes] = useState([]),
    [original, setOriginal] = useState(null);
  // 원문 나란히 보기는 기본으로 켜 둔다. 숨기려면 버튼을 눌러 끈다
  const [compare, setCompare] = useState(true),
    [originals, setOriginals] = useState(null);
  const [busy, setBusy] = useState(false),
    [message, setMessage] = useState(""),
    [saveState, setSaveState] = useState("saved"),
    [blocked, setBlocked] = useState("");
  const [available, setAvailable] = useState(1360);
  const scrollRef = useRef(null),
    tableRef = useRef(null),
    tbodyRef = useRef(null),
    textRef = useRef(null),
    popRef = useRef(null),
    opener = useRef(null);
  const requestNo = useRef(0),
    originalNo = useRef(0),
    restore = useRef(true),
    saving = useRef(false);
  const stateNow = useRef({});
  stateNow.current = { view, key };
  const update = useCallback((values) => {
    setView((prev) => {
      const next = {
        ...prev,
        ...cache.current.locations[stateNow.current.key],
        ...values,
      };
      cache.current.locations[stateNow.current.key] = next;
      return next;
    });
  }, []);
  useEffect(() => {
    cache.current.location = location;
    if (stateRef) stateRef.current = cache.current;
  }, [location, view, stateRef]);
  const load = useCallback(async () => {
    const n = ++requestNo.current;
    setLoading(true);
    try {
      const result = await api.reviewGrid(job.id, file, sheet);
      if (n === requestNo.current) {
        restore.current = true;
        setData(result);
        setRefreshError(false);
      }
      return n === requestNo.current ? result : null;
    } catch (e) {
      if (n === requestNo.current) {
        setRefreshError(true);
        setMessage(`표를 불러오지 못했습니다. ${e.message}`);
      }
      return null;
    } finally {
      if (n === requestNo.current) setLoading(false);
    }
  }, [job.id, file, sheet]);
  useEffect(() => {
    load();
    return () => {
      requestNo.current++;
      originalNo.current++;
    };
  }, [load]);
  useEffect(() => {
    api
      .piiTypes()
      .then((d) => setTypes(d.types))
      .catch((e) => setMessage(e.message));
  }, []);
  useLayoutEffect(() => {
    if (!visible || !scrollRef.current) return;
    const el = scrollRef.current;
    if (restore.current && !loading) {
      const saved = cache.current.locations[key] || view;
      el.scrollTop = saved.scrollTop;
      el.scrollLeft = saved.scrollLeft;
      restore.current = false;
    }
    setAvailable(el.clientWidth || 1360);
    const observer =
      typeof ResizeObserver !== "undefined"
        ? new ResizeObserver((entries) =>
            setAvailable(entries[0].contentRect.width),
          )
        : null;
    observer?.observe(el);
    return () => observer?.disconnect();
  }, [data, loading, visible]);
  // '처리하지 않음'으로 둔 시트는 검토할 것이 없으므로 시트 목록에서 뺀다
  const excluded = useMemo(() => {
    const all = new Map();
    for (const a of job.column_actions || []) {
      const k = `${a.file_idx}|${a.sheet}`;
      all.set(k, (all.get(k) ?? true) && a.mode === "exclude");
    }
    return new Set([...all].filter(([, off]) => off).map(([k]) => k));
  }, [job.column_actions]);
  const layout = useMemo(
    () =>
      data?.layout
        ?.map((f) => ({
          ...f,
          sheets: f.sheets.filter((s) => !excluded.has(`${f.file_idx}|${s.sheet}`)),
        }))
        .filter((f) => f.sheets.length),
    [data, excluded],
  );
  const currentFile = layout?.find((f) => f.file_idx === file);
  const currentSheet =
    currentFile?.sheets.find((s) => s.sheet === sheet) ||
    currentFile?.sheets[0];
  const sheetName = currentSheet?.sheet || sheet;
  const sourceColumns = useMemo(
    () =>
      (currentSheet?.columns || []).map((c) => ({
        ...c,
        header: columnName({ ...c, header_guess: c.header }),
      })),
    [currentSheet],
  );
  const selected = useMemo(
    () =>
      selectedReviewData(
        sourceColumns,
        data?.rows || [],
        job.column_actions,
        file,
        sheetName,
        view.showAll,
      ),
    [sourceColumns, data, job.column_actions, file, sheetName, view.showAll],
  );
  const columns = selected.columns;
  // 원문 나란히 보기: 내용이 있는 열마다 원문 열을 왼쪽에 하나 더 둔다
  const compareCols = useMemo(
    () =>
      compare
        ? new Set(
            selected.rows.flatMap((r) =>
              r.cells.filter((c) => c.editable).map((c) => c.col_key),
            ),
          )
        : new Set(),
    [compare, selected.rows],
  );
  useEffect(() => {
    if (!compare || !sheetName) {
      setOriginals(null);
      return undefined;
    }
    let live = true;
    setOriginals(null);
    api
      .gridOriginals(job.id, { file, sheet: sheetName })
      .then((r) => live && setOriginals(r.cells))
      .catch((e) => {
        if (!live) return;
        setMessage(`원문을 불러오지 못했습니다. ${e.message}`);
        setCompare(false);
      });
    return () => {
      live = false;
    };
  }, [compare, job.id, file, sheetName]);
  const slots = useMemo(
    () =>
      reviewSlotWidths(
        columns,
        selected.rows,
        available,
        view.widths,
        compareCols,
      ),
    [columns, selected.rows, available, view.widths, compareCols],
  );
  const widths = useMemo(() => slots.map((x) => x.width), [slots]);
  const slotIndex = useMemo(
    () => new Map(slots.map((x, i) => [x.key, i])),
    [slots],
  );
  const filtered = useMemo(
    () =>
      filterRows(
        selected.rows,
        view.filter,
        view.query,
        view.column,
        view.piiType,
      ),
    [selected, view.filter, view.query, view.column, view.piiType],
  );
  const pages = Math.max(1, Math.ceil(filtered.length / SIZE)),
    page = Math.min(view.page, pages - 1);
  const rows = filtered.slice(page * SIZE, (page + 1) * SIZE);
  const editing = visible && !!active;
  const wasEditing = useRef(false);
  useLayoutEffect(() => {
    if (active) {
      wasEditing.current = true;
      return;
    }
    if (wasEditing.current) {
      wasEditing.current = false;
      opener.current?.isConnected &&
        opener.current.focus({ preventScroll: true });
    }
  }, [active]);
  useEffect(() => {
    onEditing?.(editing);
    return () => onEditing?.(false);
  }, [editing, onEditing]);
  const close = useCallback(
    () => {
      if (saving.current) return false;
      if (!active) return true;
      setActive(null);
      setSelection(null);
      setPicked(null);
      setOriginal(null);
      originalNo.current++;
      return true;
    },
    [active],
  );
  useEffect(() => {
    if (!guardRef || !visible) return;
    guardRef.current = () => (active ? close() : !saving.current);
    return () => {
      guardRef.current = null;
    };
  }, [active, close, guardRef, visible]);
  useEffect(() => {
    if (!active) return;
    popRef.current?.focus();
    const keydown = (e) => {
      if (e.key === "Escape") {
        e.preventDefault();
        close();
      }
      if (e.key === "Tab") {
        const focusable = [
          ...popRef.current.querySelectorAll(
            'button:not(:disabled),select:not(:disabled),[tabindex="0"]',
          ),
        ];
        const first = focusable[0],
          last = focusable.at(-1);
        if (
          e.shiftKey &&
          (document.activeElement === first ||
            document.activeElement === popRef.current)
        ) {
          e.preventDefault();
          last?.focus();
        } else if (!e.shiftKey && document.activeElement === last) {
          e.preventDefault();
          first?.focus();
        }
      }
    };
    document.addEventListener("keydown", keydown);
    return () => document.removeEventListener("keydown", keydown);
  }, [active?.address, close]);
  useEffect(() => {
    const unload = (e) => {
      if (saving.current) {
        e.preventDefault();
        e.returnValue = "";
      }
    };
    window.addEventListener("beforeunload", unload);
    return () => window.removeEventListener("beforeunload", unload);
  }, []);
  useEffect(() => {
    if (!active) return undefined;
    let live = true;
    setOriginal(null);
    api
      .gridOriginal(job.id, {
        file,
        sheet: sheetName,
        row: active.row,
        col: active.col_index,
      })
      .then((r) => live && setOriginal(r.original))
      .catch(() => {});
    return () => {
      live = false;
    };
  }, [active?.address, active?.revision, job.id, file, sheetName]);
  const changeLocation = (nextFile, nextSheet) => {
    if (busy || !close()) return;
    const nextKey = `${nextFile}|${nextSheet}`;
    const saved = {
      ...view,
      scrollTop: scrollRef.current?.scrollTop || 0,
      scrollLeft: scrollRef.current?.scrollLeft || 0,
    };
    cache.current.locations[key] = saved;
    cache.current.locations[`${file}|${sheetName}`] = saved;
    if (currentFile?.sheets[0]?.sheet === sheetName)
      cache.current.locations[`${file}|`] = saved;
    const next = { file: nextFile, sheet: nextSheet };
    cache.current.location = next;
    setData(null);
    setLocation(next);
    setView(cache.current.locations[nextKey] || defaults());
    restore.current = true;
  };
  // 처음 열린 위치가 제외한 시트이면 처리한 첫 시트로 옮긴다
  useEffect(() => {
    if (!layout?.length || loading || !excluded.size) return;
    const target = layout.find((f) => f.file_idx === file);
    if (!target) {
      changeLocation(layout[0].file_idx, layout[0].sheets[0].sheet);
      return;
    }
    const first = data.layout.find((f) => f.file_idx === file)?.sheets[0]?.sheet;
    if (excluded.has(`${file}|${sheet || first}`))
      changeLocation(file, target.sheets[0].sheet);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [layout, loading]);
  const open = (cell, button) => {
    if (busy) return;
    opener.current = button;
    setActive(cell);
    setSelection(null);
    setPicked(null);
    setMessage("");
    originalNo.current++;
  };
  const readSelection = () => {
    const sel = window.getSelection(),
      root = textRef.current;
    if (!sel || sel.isCollapsed || !root) {
      setSelection(null);
      return;
    }
    if (!root.contains(sel.anchorNode) || !root.contains(sel.focusNode)) {
      setSelection(null);
      return;
    }
    const range = sel.getRangeAt(0),
      before = range.cloneRange();
    before.selectNodeContents(root);
    before.setEnd(range.startContainer, range.startOffset);
    const offsets = selectionOffsets(before.toString(), range.toString());
    if (
      !range.toString().trim() ||
      overlapsMask(active.pieces, offsets.start, offsets.end)
    ) {
      setSelection(null);
      setMessage("이미 가린 구간과 공백을 제외한 텍스트를 선택해 주세요.");
      return;
    }
    setSelection({ ...offsets, text: range.toString() });
    setPicked(null);
  };
  // 누르는 즉시 서버에 저장하고 화면을 새 결과로 바꾼다. 따로 저장 단계가 없다
  const apply = async (edit, done = "") => {
    if (saving.current || !active) return;
    const target = active,
      targetSheet = sheetName;
    saving.current = true;
    setBusy(true);
    setSaveState("saving");
    setMessage("");
    try {
      await api.editGrid(job.id, {
        file,
        sheet: targetSheet,
        row: target.row,
        col: target.col_index,
        revision: target.revision,
        ...edit,
      });
      onEdited?.();
      setBlocked("");
      setData((prev) => (prev ? { ...prev, export_current: false } : prev));
      setSelection(null);
      setPicked(null);
      window.getSelection()?.removeAllRanges();
      const result = await load();
      if (!result) {
        setActive(null);
        setSaveState("saved");
        setMessage(
          "변경은 저장했으나 표 갱신에 실패했습니다. 표 새로고침을 눌러 주세요.",
        );
        return;
      }
      const updated = result.rows
        .find((r) => r.row === target.row)
        ?.cells.find((c) => c.col_index === target.col_index);
      if (updated) setActive(updated);
      setSaveState("saved");
      setMessage("");
      if (done) setToast({ id: Date.now(), text: done });
      setFlash((n) => n + 1);
    } catch (e) {
      setSaveState("failed");
      setMessage(`저장하지 못했습니다. ${e.message}`);
    } finally {
      saving.current = false;
      setBusy(false);
    }
  };
  useEffect(() => {
    if (!toast) return undefined;
    const t = setTimeout(() => setToast(null), 3500);
    return () => clearTimeout(t);
  }, [toast]);
  // 수정 이력을 누르면 그 칸으로 이동해서 잠깐 표시한다
  const goTo = (e) => {
    if (busy || !close()) return;
    const address = `${e.col_key}${e.row_no}`;
    if (e.file_idx !== file || e.sheet !== sheetName)
      changeLocation(e.file_idx, e.sheet);
    setJump({ file: e.file_idx, sheet: e.sheet, row: e.row_no, address });
  };
  useEffect(() => {
    if (!jump || loading || !data) return;
    if (jump.file !== file || jump.sheet !== sheetName) return;
    const idx = selected.rows.findIndex((r) => r.row === jump.row);
    if (idx < 0) {
      setJump(null);
      return;
    }
    const wantPage = Math.floor(idx / SIZE);
    if (
      view.filter !== "all" ||
      view.query ||
      view.column ||
      view.piiType ||
      page !== wantPage
    ) {
      update({
        filter: "all",
        query: "",
        column: "",
        piiType: "",
        page: wantPage,
        scrollTop: 0,
      });
      return;
    }
    const td = scrollRef.current?.querySelector(
      `td[data-address="${jump.address}"]`,
    );
    setJump(null);
    if (!td) return;
    td.scrollIntoView({ block: "center", inline: "center", behavior: "smooth" });
    td.classList.add("jump-flash");
    setTimeout(() => td.classList.remove("jump-flash"), 2400);
  }, [
    jump,
    loading,
    data,
    selected.rows,
    page,
    view.filter,
    view.query,
    view.column,
    view.piiType,
    file,
    sheetName,
    update,
  ]);
  const validate = async () => {
    if (saving.current || !close()) return;
    saving.current = true;
    setBusy(true);
    setBlocked("");
    setMessage("결과 파일을 준비하고 있습니다…");
    try {
      const server = await api.health();
      if (server.capabilities?.optional_review !== true) {
        throw new Error(
          "현재 처리 서버가 이전 다운로드 정책을 사용 중입니다. Start-Web.ps1 -Restart로 서버를 재시작한 뒤 다시 시도해 주세요. 현재 저장된 수정 내용은 그대로 유지됩니다.",
        );
      }
      const result = await api.validateReview(job.id);
      if (!result.ok) {
        // 이유가 여럿이면 한꺼번에 보여 줘서 여러 번 시도하지 않게 한다
        const reasons = [
          ...new Set((result.issues || []).map((i) => i.reason).filter(Boolean)),
        ];
        setMessage("");
        setBlocked(
          `결과 파일을 준비하지 못했습니다. ${reasons.join(" · ") || "다시 시도해 주세요."}`,
        );
        return;
      }
      await load();
      const latest = await api.job(job.id);
      if (!latest.workflow?.can_download)
        throw new Error(
          "최신 검증 상태를 확인하지 못했습니다. 다시 검증해 주세요.",
        );
      setMessage("");
      saving.current = false;
      await onDownload?.(latest);
    } catch (e) {
      setMessage(`검증 실패: ${e.message}`);
    } finally {
      saving.current = false;
      setBusy(false);
    }
  };
  // 끄는 동안에는 React 를 거치지 않고 표의 열 너비만 바로 바꾼다(끊기지 않게).
  // 손을 떼면 그 값을 화면 상태로 저장한다.
  const paintColumns = (ws) => {
    const table = tableRef.current;
    if (!table) return;
    const list = [80, ...ws, 64];
    const cols = table.querySelectorAll(":scope > colgroup > col");
    list.forEach((w, i) => {
      if (cols[i]) cols[i].style.width = `${w}px`;
    });
    table.style.width = `${list.reduce((a, b) => a + b, 0)}px`;
  };
  const dragWith = (e, onMove, onEnd) => {
    e.preventDefault();
    const handle = e.currentTarget;
    handle.setPointerCapture(e.pointerId);
    handle.classList.add("dragging");
    document.body.classList.add("sheet-dragging");
    const move = (ev) => onMove(ev);
    const end = () => {
      handle.removeEventListener("pointermove", move);
      handle.removeEventListener("pointerup", end);
      handle.removeEventListener("pointercancel", end);
      handle.classList.remove("dragging");
      document.body.classList.remove("sheet-dragging");
      onEnd();
    };
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", end);
    handle.addEventListener("pointercancel", end);
  };
  // 경계선(칸 i 와 i+1 사이)을 끌면 그 양옆 두 칸만 바뀐다. 나머지 칸과 표 전체 너비는 그대로다.
  const widthsAfter = (changes) => {
    const next = { ...stateNow.current.view.widths };
    for (const [idx, w] of Object.entries(changes))
      next[slots[idx].key] = Math.round(w);
    return next;
  };
  const slotWidths = (overrides) =>
    reviewSlotWidths(
      columns,
      selected.rows,
      available,
      overrides,
      compareCols,
    ).map((x) => x.width);
  const resizeDivider = (e, i) => {
    const startX = e.clientX,
      start = widths.slice(),
      keep = scrollRef.current?.scrollLeft || 0;
    let next = null;
    dragWith(
      e,
      (ev) => {
        next = widthsAfter(dragDivider(start, i, ev.clientX - startX));
        paintColumns(slotWidths(next));
        // 표 길이가 바뀌어도 보던 자리가 밀리지 않게 한다
        if (scrollRef.current) scrollRef.current.scrollLeft = keep;
      },
      () => {
        if (next) update({ widths: next });
      },
    );
  };
  // 칸 si 의 왼쪽(side=left) 또는 오른쪽(side=right) 경계 손잡이. 같은 경계를 양쪽 칸이 잡을 수 있다
  const dividerFor = (si, side, label) => {
    const i = side === "left" ? si - 1 : si;
    if (i < 0) return null;
    return (
      <span
        className={`column-resizer ${side}`}
        role="separator"
        aria-label={`${label} 너비`}
        aria-orientation="vertical"
        aria-valuenow={Math.round(widths[i])}
        title="좌우로 끌어 너비를 조절합니다 (양옆 칸만 바뀝니다)"
        tabIndex={side === "right" ? 0 : -1}
        onPointerDown={(e) => resizeDivider(e, i)}
        onMouseDown={(e) => e.preventDefault()}
        onKeyDown={(e) => {
          if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
          e.preventDefault();
          update({
            widths: widthsAfter(
              dragDivider(widths, i, e.key === "ArrowRight" ? 20 : -20),
            ),
          });
        }}
      />
    );
  };
  // 행 높이: 행마다(rowNo) 또는 모든 행(null)
  const paintRow = (el, h) => {
    el.classList.add("row-fixed");
    el.style.setProperty("--row-h", `${h}px`);
    el.style.setProperty("--row-lines", String(rowLines(h)));
  };
  const clampRow = (h) => Math.max(MIN_ROW, Math.min(MAX_ROW, Math.round(h)));
  const resizeRow = (e, rowNo) => {
    const tr = e.currentTarget.closest("tr"),
      all = rowNo === null,
      el = all ? tbodyRef.current : tr,
      startY = e.clientY,
      startH = (all ? tbodyRef.current?.firstElementChild : tr)?.offsetHeight || MIN_ROW;
    if (!el) return;
    let h = null;
    dragWith(
      e,
      (ev) => {
        h = clampRow(startH + ev.clientY - startY);
        paintRow(el, h);
      },
      () => {
        if (h === null) return;
        if (all) update({ rowHeightAll: h, rowHeights: {} });
        else
          update({
            rowHeights: { ...stateNow.current.view.rowHeights, [rowNo]: h },
          });
      },
    );
  };
  const resetRow = (rowNo) => {
    if (rowNo === null) update({ rowHeightAll: 0, rowHeights: {} });
    else {
      const { [rowNo]: _gone, ...rest } = view.rowHeights || {};
      update({ rowHeights: rest });
    }
  };
  const rowResizerFor = (rowNo, label, focusable = true) => (
    <span
      className="row-resizer"
      role="separator"
      aria-orientation="horizontal"
      aria-label={label}
      title={`${label} (위아래로 끌기 · 더블클릭하면 원래대로)`}
      tabIndex={focusable ? 0 : -1}
      onPointerDown={(e) => resizeRow(e, rowNo)}
      onMouseDown={(e) => e.preventDefault()}
      onClick={(e) => e.stopPropagation()}
      onDoubleClick={(e) => {
        e.stopPropagation();
        resetRow(rowNo);
      }}
      onKeyDown={(e) => {
        e.stopPropagation();
        if (e.key !== "ArrowUp" && e.key !== "ArrowDown") return;
        e.preventDefault();
        const tr = e.currentTarget.closest("tr");
        const now =
          (rowNo === null ? tbodyRef.current?.firstElementChild : tr)
            ?.offsetHeight || MIN_ROW;
        const h = clampRow(now + (e.key === "ArrowDown" ? LINE_STEP : -LINE_STEP));
        if (rowNo === null) update({ rowHeightAll: h, rowHeights: {} });
        else
          update({
            rowHeights: { ...(view.rowHeights || {}), [rowNo]: h },
          });
      }}
    />
  );
  // 수정창 위쪽 열 탭: 같은 행에서 수정할 수 있는 칸들
  const tabCells = active
    ? (selected.rows.find((r) => r.row === active.row)?.cells || []).filter(
        (c) => c.editable,
      )
    : [];
  const resizeArea = (e) => {
    const startY = e.clientY,
      startHeight = scrollRef.current?.offsetHeight || 400,
      handle = e.currentTarget;
    handle.setPointerCapture(e.pointerId);
    const move = (ev) =>
      update({
        areaHeight: Math.max(160, Math.min(1800, startHeight + ev.clientY - startY)),
      });
    const end = () => {
      handle.removeEventListener("pointermove", move);
      handle.removeEventListener("pointerup", end);
      handle.removeEventListener("pointercancel", end);
    };
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", end);
    handle.addEventListener("pointercancel", end);
  };
  const filterChange = (values) => {
    update({ ...values, page: 0, scrollTop: 0 });
    if (scrollRef.current) scrollRef.current.scrollTop = 0;
  };
  return (
    <section className="sheet-review" aria-label="엑셀 마스킹 검토">
      <div className="review-content" inert={active ? "" : undefined}>
        {(job.files.length > 1 || (currentFile?.sheets.length || 0) > 1) && (
          <div className="sheet-filebar">
            {job.files.length > 1 && (
              <select
                aria-label="검토 파일"
                disabled={busy || loading}
                value={file}
                onChange={(e) => changeLocation(Number(e.target.value), "")}
              >
                {(
                  layout ||
                  job.files.map((f) => ({ file_idx: f.idx, file: f.name }))
                ).map((f) => (
                  <option key={f.file_idx} value={f.file_idx}>
                    {f.file}
                  </option>
                ))}
              </select>
            )}
            {(currentFile?.sheets.length || 0) > 1 && (
              <div className="sheet-tabs" role="tablist" aria-label="시트">
                {currentFile.sheets.map((s) => (
                  <button
                    role="tab"
                    aria-selected={s.sheet === sheetName}
                    disabled={busy}
                    className={s.sheet === sheetName ? "selected" : ""}
                    key={s.sheet}
                    onClick={() => changeLocation(file, s.sheet)}
                  >
                    {s.sheet}
                    {s.hidden ? " · 숨김" : ""}
                  </button>
                ))}
              </div>
            )}
          </div>
        )}
        <div className="sheet-toolbar">
          <input
            type="search"
            aria-label="민원 내용 검색"
            placeholder="⌕  검색"
            value={view.query}
            disabled={busy}
            onChange={(e) => filterChange({ query: e.target.value })}
          />
          <div className="sheet-filters" aria-label="검토 필터">
            {FILTERS.map(([value, label]) => (
              <button
                key={value}
                aria-pressed={view.filter === value}
                disabled={busy}
                className={view.filter === value ? "selected" : ""}
                onClick={() => filterChange({ filter: value })}
              >
                {label}{" "}
                <span>
                  {filterRows(selected.rows, value, "").length.toLocaleString()}
                </span>
              </button>
            ))}
          </div>
          <span className="spacer" />
          <button
            type="button"
            role="switch"
            aria-checked={compare}
            className={"switch" + (compare ? " on" : "")}
            disabled={busy}
            onClick={() => setCompare((v) => !v)}
          >
            <span className="switch-track">
              <span className="switch-thumb" />
            </span>
            원본 함께 보기
          </button>
          {[
            {
              Icon: ColumnsIcon,
              label: view.showAll ? "선택한 열만 보기" : "전체 열 보기",
              pressed: !!view.showAll,
              run: () => filterChange({ showAll: !view.showAll, column: "" }),
            },
            {
              Icon: HistoryIcon,
              label: view.history ? "수정 이력 닫기" : "수정 이력 보기",
              pressed: !!view.history,
              run: () => update({ history: !view.history }),
            },
            {
              Icon: ResetSizeIcon,
              label: "표 크기 초기화",
              run: () =>
                update({
                  widths: {},
                  rowHeights: {},
                  rowHeightAll: 0,
                  areaHeight: 0,
                }),
            },
          ].map(({ Icon, label, pressed, run }) => (
            <button
              key={label}
              type="button"
              className="tool-icon"
              aria-label={label}
              data-tip={label}
              aria-pressed={pressed}
              disabled={busy}
              onClick={run}
            >
              <Icon />
            </button>
          ))}
        </div>
        <div className="sheet-workspace">
          <div
            ref={scrollRef}
            className="sheet-scroll"
            style={view.areaHeight ? { height: view.areaHeight } : undefined}
            tabIndex={0}
            aria-label="민원 표 · 세로 스크롤로 전체 내용 확인"
            aria-busy={loading}
            onScroll={(e) => {
              if (!visible || loading) return;
              const pos = {
                ...stateNow.current.view,
                scrollTop: e.currentTarget.scrollTop,
                scrollLeft: e.currentTarget.scrollLeft,
              };
              cache.current.locations[key] = pos;
              stateNow.current.view = pos;
            }}
          >
            <table
              ref={tableRef}
              className="spreadsheet"
              style={{ width: widths.reduce((a, b) => a + b, 144) }}
            >
              <colgroup>
                <col style={{ width: 80 }} />
                {widths.map((w, i) => (
                  <col key={slots[i].key} style={{ width: w }} />
                ))}
                <col style={{ width: 64 }} />
              </colgroup>
              <thead>
                <tr>
                  <th className="sheet-row-number" scope="col">
                    행{rowResizerFor(null, "모든 행 높이 조절")}
                  </th>
                  {columns.map((c) => {
                    const mi = slotIndex.get(c.col_key),
                      oi = slotIndex.get(originalKey(c.col_key));
                    return (
                      <Fragment key={c.col_key}>
                        {oi !== undefined && (
                          <th scope="col" className="sheet-original-head">
                            {dividerFor(oi, "left", `${c.header} 원문`)}
                            {c.header} · 원문
                            {dividerFor(oi, "right", `${c.header} 원문`)}
                          </th>
                        )}
                        <th scope="col" title={`${c.col_key} · ${c.header}`}>
                          {dividerFor(mi, "left", c.header)}
                          {c.header}
                          {oi !== undefined ? " · 마스킹" : ""}
                          {dividerFor(mi, "right", c.header)}
                        </th>
                      </Fragment>
                    );
                  })}
                  <th scope="col">검토</th>
                </tr>
              </thead>
              <tbody
                ref={tbodyRef}
                className={view.rowHeightAll ? "row-fixed" : undefined}
                style={
                  view.rowHeightAll
                    ? {
                        "--row-h": `${view.rowHeightAll}px`,
                        "--row-lines": rowLines(view.rowHeightAll),
                      }
                    : undefined
                }
              >
                {loading ? (
                  <tr>
                    <td
                      colSpan={columns.length + compareCols.size + 2}
                      className="sheet-empty"
                    >
                      엑셀을 불러오는 중…
                    </td>
                  </tr>
                ) : !rows.length ? (
                  <tr>
                    <td
                      colSpan={columns.length + compareCols.size + 2}
                      className="sheet-empty"
                    >
                      <div className="empty-state">
                        <SearchIcon />
                        <strong>
                          {view.query
                            ? `‘${view.query}’ 검색 결과가 없습니다`
                            : "표시할 행이 없습니다"}
                        </strong>
                        {(view.query || view.filter !== "all") && (
                          <button
                            onClick={() =>
                              filterChange({
                                query: "",
                                filter: "all",
                                column: "",
                                piiType: "",
                              })
                            }
                          >
                            검색·필터 지우기
                          </button>
                        )}
                      </div>
                    </td>
                  </tr>
                ) : (
                  rows.map((row) => {
                    const targets = row.cells.filter((c) => c.editable),
                      attention = targets.some(
                        (c) => c.needs_review || c.suspect,
                      ),
                      preferred =
                        targets.find((c) => c.needs_review || c.suspect) ||
                        targets.find((c) => /본문|내용|질문/.test(c.header)) ||
                        targets.reduce(
                          (best, c) =>
                            !best || c.display.length > best.display.length
                              ? c
                              : best,
                          null,
                        ) ||
                        row.cells[0];
                    return (
                      <tr
                        key={row.row}
                        className={view.rowHeights?.[row.row] ? "row-fixed" : undefined}
                        style={
                          view.rowHeights?.[row.row]
                            ? {
                                "--row-h": `${view.rowHeights[row.row]}px`,
                                "--row-lines": rowLines(view.rowHeights[row.row]),
                              }
                            : undefined
                        }
                      >
                        <th
                          scope="row"
                          className="sheet-row-number"
                          title="원본 엑셀 행 번호"
                        >
                          <div className="row-number-inner">
                            <span className="row-number-text">
                              {row.row}
                              {row.hidden && " ◦"}
                            </span>
                            {attention && (
                              <span className="row-badge">확인 필요</span>
                            )}
                          </div>
                          {rowResizerFor(row.row, `${row.row}행 높이 조절`)}
                        </th>
                        {row.cells.map((cell) => (
                          <Fragment key={cell.col_key}>
                            {compareCols.has(cell.col_key) && (
                              <td
                                className="sheet-original-cell"
                                aria-label="원문"
                              >
                                {rowResizerFor(row.row, `${row.row}행 높이 조절`, false)}
                                <div className="sheet-cell-preview">
                                  {originals === null ? (
                                    <span className="sub">불러오는 중…</span>
                                  ) : (
                                    originalSegments(
                                      originals[
                                        `${cell.row}:${cell.col_index}`
                                      ],
                                      cell.pieces,
                                    ).map((seg, i) =>
                                      seg.masked ? (
                                        <mark
                                          key={i}
                                          title={`${withRo(seg.label)} 가려진 부분`}
                                        >
                                          {seg.text}
                                        </mark>
                                      ) : (
                                        <span key={i}>{seg.text}</span>
                                      ),
                                    )
                                  )}
                                </div>
                              </td>
                            )}
                            <td
                              data-address={cell.address}
                              className={
                                (cell.suspect ? "suspect " : "") +
                                (cell.editable ? "sheet-editable" : "")
                              }
                              tabIndex={cell.editable && !busy ? 0 : undefined}
                              aria-label={
                                cell.editable
                                  ? `${row.row}행 ${cell.header || ""} 수정`
                                  : undefined
                              }
                              onClick={(e) => {
                                if (!cell.editable || busy) return;
                                if (!window.getSelection()?.isCollapsed) return;
                                open(cell, e.currentTarget);
                              }}
                              onKeyDown={(e) => {
                                if (!cell.editable || busy) return;
                                if (e.key === "Enter") {
                                  e.preventDefault();
                                  open(cell, e.currentTarget);
                                }
                              }}
                            >
                              {rowResizerFor(row.row, `${row.row}행 높이 조절`, false)}
                              <div className="sheet-cell-preview">
                                <Pieces cell={cell} />
                              </div>
                              {cell.manual && (
                                <span
                                  className="manual-dot"
                                  title="수동 수정 있음"
                                >
                                  ●
                                </span>
                              )}
                            </td>
                          </Fragment>
                        ))}
                        <td className="row-review">
                          {rowResizerFor(row.row, `${row.row}행 높이 조절`, false)}
                          <div className="row-review-inner">
                            <button
                              className="icon-button"
                              disabled={busy || !preferred}
                              onClick={(e) => open(preferred, e.currentTarget)}
                              aria-label={`${row.row}행 수정`}
                              title="수정"
                            >
                              <PencilIcon />
                            </button>
                          </div>
                        </td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>
          <div
            className="sheet-resize-bar"
            role="separator"
            aria-orientation="horizontal"
            aria-label="표 높이 조절 (위아래로 끌기, 더블클릭하면 원래대로)"
            title="위아래로 끌어 표 높이를 조절합니다 · 더블클릭하면 원래대로"
            tabIndex={0}
            onPointerDown={resizeArea}
            onDoubleClick={() => update({ areaHeight: 0 })}
            onKeyDown={(e) => {
              if (e.key !== "ArrowUp" && e.key !== "ArrowDown") return;
              e.preventDefault();
              const now = scrollRef.current?.offsetHeight || 400;
              update({
                areaHeight: Math.max(
                  160,
                  now + (e.key === "ArrowDown" ? 40 : -40),
                ),
              });
            }}
          >
            <span />
          </div>
          <div className="sheet-pagination">
            <span>{filtered.length.toLocaleString()}행</span>
            <span className="spacer" />
            {pages > 1 && (
              <>
                <button
                  disabled={page === 0}
                  onClick={() => {
                    update({ page: page - 1, scrollTop: 0 });
                    if (scrollRef.current) scrollRef.current.scrollTop = 0;
                  }}
                >
                  이전
                </button>
                <span>
                  {page + 1} / {pages}
                </span>
                <button
                  disabled={page + 1 >= pages}
                  onClick={() => {
                    update({ page: page + 1, scrollTop: 0 });
                    if (scrollRef.current) scrollRef.current.scrollTop = 0;
                  }}
                >
                  다음
                </button>
              </>
            )}
          </div>
        </div>
        {blocked && !active && (
          <div className="banner bad" role="alert">
            {blocked}
            <button onClick={() => setBlocked("")}>닫기</button>
          </div>
        )}
        {message && !active && (
          <div
            className={saveState === "failed" ? "banner bad" : "sheet-message"}
            role="status"
          >
            {message}
            {!loading && (!data || refreshError) && (
              <button onClick={load}>표 새로고침</button>
            )}
          </div>
        )}
        {view.history && (
          <div className="sheet-history">
            <h2>수정 이력 · {data?.edit_count || 0}건</h2>
            {!data?.edits.length && <p>저장된 수정 내역이 없습니다.</p>}
            {data?.edits.map((e) => (
              <button
                type="button"
                className="history-row"
                key={e.id}
                disabled={busy}
                title="누르면 해당 칸으로 이동합니다"
                onClick={() => goTo(e)}
              >
                <time>{e.at.replace("T", " ")}</time>
                <span>
                  {job.files.find((f) => f.idx === e.file_idx)?.name} {e.sheet}{" "}
                  · {e.col_key}
                  {e.row_no}
                </span>
                <span>
                  {
                    {
                      add: "추가 마스킹",
                      release: "마스킹 해제",
                      restore: "마스킹 복원",
                      retype: "유형 변경",
                    }[e.action]
                  }{" "}
                  · {types.find((t) => t.code === e.type)?.label || e.type}
                </span>
                <span className="history-go">이동 →</span>
              </button>
            ))}
          </div>
        )}
        <div className="sheet-footer">
          <span className="spacer" />
          {(busy || saveState === "failed") && (
            <span
              className={
                "status-pill " + (saveState === "failed" ? "warning" : "sub")
              }
              role="status"
            >
              {busy ? "처리 중…" : "저장 실패 · 수정 내용 유지됨"}
            </span>
          )}
          <button
            className="primary"
            disabled={busy || loading || !data}
            onClick={validate}
          >
            다운로드
          </button>
        </div>
      </div>
      {active && (
        <div
          ref={popRef}
          tabIndex={-1}
          role="dialog"
          aria-modal="true"
          aria-labelledby="cell-editor-title"
          className="sheet-popover"
        >
          <div className="sheet-popover-head">
            <h2 id="cell-editor-title">
              {active.row}행 수정 · {sheetName}
            </h2>
          </div>
          {tabCells.length > 1 && (
            <div className="edit-tabs" role="tablist" aria-label="수정할 열">
              {tabCells.map((c) => (
                <button
                  key={c.address}
                  role="tab"
                  aria-selected={c.address === active.address}
                  className={c.address === active.address ? "selected" : ""}
                  disabled={busy}
                  onClick={() => open(c, opener.current)}
                >
                  {c.header || c.col_key}
                  {(c.needs_review || c.suspect) && (
                    <span className="tab-flag">확인 필요</span>
                  )}
                </button>
              ))}
            </div>
          )}
          {original !== null && (
            <div className="sheet-original" aria-label="원문">
              {originalSegments(original, active.pieces).map((seg, i) =>
                seg.masked ? (
                  <mark key={i}>{seg.text}</mark>
                ) : (
                  <span key={i}>{seg.text}</span>
                ),
              )}
            </div>
          )}
          <div
            key={`result-${flash}`}
            ref={textRef}
            tabIndex={0}
            className={"sheet-selectable" + (flash ? " flashed" : "")}
            aria-label="마스킹 결과 · 가릴 부분을 드래그하거나 노란 단어를 누르세요"
            onMouseUp={readSelection}
            onKeyUp={readSelection}
          >
            <Pieces
              cell={active}
              picked={picked}
              onPick={(p) => {
                setPicked(p);
                setSelection(null);
              }}
            />
          </div>
          <div
            className={
              "edit-panel" +
              (picked ? " is-picked" : selection ? " is-selecting" : "")
            }
            role="group"
            aria-label="수정 도구"
          >
            {picked ? (
              <>
                <span>
                  <mark>{picked.text}</mark> {withRo(picked.label)} 가려진 부분
                </span>
                <span className="spacer" />
                <label>
                  유형{" "}
                  <select
                    aria-label="유형 변경"
                    disabled={busy}
                    value={picked.type}
                    onChange={(e) =>
                      apply(
                        {
                          span_id: picked.span_id,
                          span_action: "retype",
                          type: e.target.value,
                        },
                        "유형을 바꿨습니다",
                      )
                    }
                  >
                    {types.map((t) => (
                      <option key={t.code} value={t.code}>
                        {t.label}
                      </option>
                    ))}
                  </select>
                </label>
                <button
                  className="primary"
                  disabled={busy}
                  onClick={() =>
                    apply(
                      { span_id: picked.span_id, span_action: "release" },
                      `${picked.label} 마스킹을 해제했습니다`,
                    )
                  }
                >
                  개인정보 아님 · 해제
                </button>
              </>
            ) : selection ? (
              <>
                <span>
                  <strong className="selected-text">{selection.text}</strong>{" "}
                  선택됨
                </span>
                <span className="spacer" />
                <label>
                  유형{" "}
                  <select
                    aria-label="개인정보 유형"
                    disabled={busy}
                    value={addType}
                    onChange={(e) => setAddType(e.target.value)}
                  >
                    {types.map((t) => (
                      <option key={t.code} value={t.code}>
                        {t.label}
                      </option>
                    ))}
                  </select>
                </label>
                <button
                  className="primary"
                  disabled={busy || !active.editable || !types.length}
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={() =>
                    apply(
                      { start: selection.start, end: selection.end, type: addType },
                      "선택한 부분을 가렸습니다",
                    )
                  }
                >
                  가리기
                </button>
              </>
            ) : (
              <p className="sheet-hint">
                가릴 부분은 <strong>드래그</strong>하고, 노란 단어는{" "}
                <strong>눌러서</strong> 해제하거나 유형을 바꾸세요. 누르면
                바로 반영됩니다.
              </p>
            )}
          </div>
          {active.reason && (
            <p className={active.suspect ? "danger" : "warning"}>
              {active.reason}
              {active.confirmed ? " · 확인 완료" : ""}
            </p>
          )}
          {busy ? (
            <p className="sub" role="status">
              저장 중…
            </p>
          ) : (
            message && (
              <p
                className={saveState === "failed" ? "danger" : "edit-done"}
                role="status"
              >
                {saveState === "failed" ? "" : "✓ "}
                {message}
              </p>
            )
          )}
          {saveState === "failed" && (
            <button
              disabled={busy}
              onClick={async () => {
                const result = await load();
                const latest = result?.rows
                  .find((r) => r.row === active.row)
                  ?.cells.find((c) => c.col_index === active.col_index);
                if (latest) {
                  setActive(latest);
                  setSelection(null);
                  setPicked(null);
                  setSaveState("saved");
                  if (latest.revision !== active.revision) onEdited?.();
                  setMessage("서버에 저장된 최신 내용을 다시 불러왔습니다.");
                }
              }}
            >
              최신 내용 다시 불러오기
            </button>
          )}
          <div className="sheet-popover-actions">
            <button
              disabled={busy || !active.undo.length}
              onClick={() =>
                apply({ undo: active.undo.at(-1).id }, "되돌렸습니다")
              }
            >
              ↶ 되돌리기
            </button>
            <span className="spacer" />
            {active.needs_review && !active.suspect && active.editable && (
              <button
                disabled={busy}
                onClick={() =>
                  apply({ acknowledge: true }, "확인 완료로 표시했습니다")
                }
              >
                확인 완료
              </button>
            )}
            <button className="primary" disabled={busy} onClick={() => close()}>
              닫기
            </button>
          </div>
        </div>
      )}
      {toast && (
        <div className="toast" role="status" key={toast.id}>
          ✓ {toast.text}
        </div>
      )}
    </section>
  );
}
