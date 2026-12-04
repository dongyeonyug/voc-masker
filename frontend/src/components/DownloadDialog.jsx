import { useEffect, useRef, useState } from "react";
import { api } from "../api";
import { resultState } from "../jobPresentation";
import { downloadFile } from "../download";
import OutputPreview from "./OutputPreview";
import useDialogFocus from "./useDialogFocus";

// 결과 확인 화면 위에 열리는 다운로드 창. 받을 파일을 미리 보고 한 번에 받는다.
export default function DownloadDialog({ job, dirty, onClose, onReview }) {
  const [summary, setSummary] = useState(null),
    [loading, setLoading] = useState(true),
    [error, setError] = useState(""),
    [refresh, setRefresh] = useState(0),
    [downloading, setDownloading] = useState(false),
    [downloadError, setDownloadError] = useState("");
  const outputs = job.files.filter((f) => f.out && f.status === "done");
  const multi = outputs.length > 1;
  const targets = [
    ...outputs.map((f) => ({
      key: `file:${f.idx}`,
      label: f.name.replace(/\.(xlsx|xlsm)$/i, "_마스킹.xlsx"),
      url: api.dlFile(job.id, f.idx),
    })),
    ...(multi && job.has_combined
      ? [
          {
            key: "combined",
            label: "통합_마스킹.xlsx",
            url: api.dlCombined(job.id),
          },
        ]
      : []),
    ...(multi
      ? [{ key: "zip", label: "마스킹_전체.zip", url: api.dlZip(job.id) }]
      : []),
  ];
  const [pick, setPick] = useState(multi ? "zip" : targets[0]?.key);
  const target = targets.find((t) => t.key === pick) || targets[0];
  const ref = useRef(null);
  useDialogFocus(ref, onClose);
  useEffect(() => {
    let active = true;
    setLoading(true);
    setError("");
    api
      .reviewSummary(job.id)
      .then((s) => active && setSummary(s))
      .catch((e) => active && setError(e.message))
      .finally(() => active && setLoading(false));
    return () => {
      active = false;
    };
  }, [job.id, refresh]);
  const state = resultState(job, summary, { dirty, loading, error });
  const download = async () => {
    if (!target || downloading) return;
    setDownloading(true);
    setDownloadError("");
    try {
      await downloadFile(target.url, target.label);
    } catch (e) {
      setDownloadError(`다운로드하지 못했습니다. ${e.message}`);
    } finally {
      setDownloading(false);
    }
  };
  return (
    <div
      className="dialog-backdrop"
      onMouseDown={(e) => e.target === e.currentTarget && onClose()}
    >
      <div
        ref={ref}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        aria-labelledby="download-title"
        className="dialog download-dialog"
      >
        <div className="dialog-head">
          <h2 id="download-title">다운로드</h2>
          <button onClick={onClose}>닫기</button>
        </div>
        {state.canDownload && outputs.length > 0 && (
          <OutputPreview job={job} outputs={outputs} />
        )}
        {loading && !state.canDownload && (
          <p className="sub">결과 파일을 확인하는 중…</p>
        )}
        {error && (
          <div className="banner bad" role="alert">
            {error}
            <button onClick={() => setRefresh((n) => n + 1)}>다시 확인</button>
          </div>
        )}
        {!state.canDownload && !loading && !error && (
          <div className="banner warn" role="alert">
            수정한 내용을 반영한 결과 파일을 다시 준비해야 합니다.
            <button onClick={onReview}>결과 확인으로</button>
          </div>
        )}
        {downloadError && (
          <div className="banner bad" role="alert">
            {downloadError}
          </div>
        )}
        <div className="dialog-actions">
          <span className="spacer" />
          {targets.length > 1 && (
            <select
              aria-label="받을 파일"
              value={target?.key}
              disabled={downloading}
              onChange={(e) => setPick(e.target.value)}
            >
              {targets.map((t) => (
                <option key={t.key} value={t.key}>
                  {t.label}
                </option>
              ))}
            </select>
          )}
          <button
            className="primary"
            disabled={!state.canDownload || !target || downloading}
            onClick={download}
          >
            {downloading ? "받는 중…" : "다운로드 ↓"}
          </button>
        </div>
      </div>
    </div>
  );
}
