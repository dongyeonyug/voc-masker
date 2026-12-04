import { useEffect, useMemo, useState } from "react";
import { api } from "../api";

// 다운로드될 엑셀의 앞부분을 보여준다. 서버가 검증을 통과한 산출 파일을 그대로 읽어 준다.
export default function OutputPreview({ job, outputs }) {
  const targets = useMemo(() => {
    const list = outputs.map((f) => ({
      key: `file:${f.idx}`,
      label: f.name.replace(/\.(xlsx|xlsm)$/i, "_마스킹.xlsx"),
      load: () => api.previewFile(job.id, f.idx),
    }));
    if (outputs.length > 1 && job.has_combined)
      list.push({
        key: "combined",
        label: "통합_마스킹.xlsx",
        load: () => api.previewCombined(job.id),
      });
    return list;
  }, [job.id, job.has_combined, outputs]);
  const [target, setTarget] = useState(targets[0]?.key),
    [sheet, setSheet] = useState(0),
    [data, setData] = useState(null),
    [error, setError] = useState(""),
    [loading, setLoading] = useState(false);
  const current = targets.find((t) => t.key === target) || targets[0];
  useEffect(() => {
    if (!current) return undefined;
    let live = true;
    setLoading(true);
    setError("");
    setData(null);
    setSheet(0);
    current
      .load()
      .then((d) => live && setData(d))
      .catch((e) => live && setError(e.message))
      .finally(() => live && setLoading(false));
    return () => {
      live = false;
    };
  }, [current?.key, job.id]);
  if (!current) return null;
  const ws = data?.sheets?.[sheet];
  return (
    <div className="download-preview">
      <div className="download-preview-head">
        {targets.length > 1 &&
          targets.map((t) => (
            <button
              key={t.key}
              aria-pressed={t.key === current.key}
              onClick={() => setTarget(t.key)}
            >
              {t.label}
            </button>
          ))}
        {data?.sheets?.length > 1 &&
          data.sheets.map((s, i) => (
            <button
              key={s.name}
              aria-pressed={i === sheet}
              onClick={() => setSheet(i)}
            >
              시트 {s.name}
            </button>
          ))}
      </div>
      {loading && <p className="sub">미리보기를 불러오는 중…</p>}
      {error && (
        <p className="warning" role="alert">
          미리보기를 불러오지 못했습니다. {error}
        </p>
      )}
      {ws && (
        <>
          <p className="sub">
            {ws.rows.length < ws.total_rows
              ? `미리보기 · 처음 ${ws.rows.length.toLocaleString()}행 (전체 ${ws.total_rows.toLocaleString()}행)`
              : `전체 ${ws.total_rows.toLocaleString()}행`}
            {ws.total_cols > ws.cols_shown
              ? ` · ${ws.cols_shown}열까지 표시`
              : ""}
          </p>
          <div
            className="preview-scroll"
            tabIndex={0}
            aria-label="다운로드될 엑셀 미리보기"
          >
            <table className="preview-table">
              <tbody>
                {ws.rows.map((r, ri) => (
                  <tr key={ri}>
                    <td className="preview-rn">{ri + 1}</td>
                    {r.map((v, ci) => (
                      <td key={ci}>{v}</td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
    </div>
  );
}
