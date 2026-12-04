import { processingPhase } from "../jobPresentation";
import { ErrorPage } from "./WorkflowLayout";

// 처리 중이거나 처리하지 못한 작업의 화면. 끝난 작업은 결과 확인 화면에서 다룬다.
export default function JobPage({
  job,
  onBack,
  onCancel,
  onResume,
  onRetry,
  busy,
}) {
  const phase = processingPhase(job);
  const percent = Math.max(0, Math.min(100, Number(job.percent) || 0));
  if (["failed", "cancelled"].includes(job.status))
    return (
      <ErrorPage
        title={job.files.map((f) => f.name).join(" · ")}
        summary={job.status === "cancelled" ? "처리를 중단했습니다." : undefined}
        message={
          job.status === "cancelled"
            ? "이어서 처리하거나 이전 단계에서 다시 시작할 수 있습니다."
            : job.error || job.message || "작업이 완료되지 않았습니다."
        }
        stage={job.status === "cancelled" ? undefined : job.message}
        onBack={onBack}
        onRetry={job.resumable ? onResume : onRetry}
        retryLabel={job.resumable ? "이어서 처리하기" : "다시 시도"}
        busy={busy}
      />
    );
  return (
    <section className="job-page">
      <div className="panel processing-panel">
        <h2>{job.files.map((f) => f.name).join(" · ")}</h2>
        <div className="progress-head">
          <span>
            {phase === "writing"
              ? "결과 파일 만드는 중"
              : phase === "reading"
                ? "파일 읽는 중"
                : "개인정보 가리는 중"}
          </span>
          <strong>{percent}%</strong>
        </div>
        <div
          className="track"
          role="progressbar"
          aria-label="마스킹 처리 진행률"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={percent}
        >
          <div className="fill" style={{ width: `${percent}%` }} />
        </div>
        <div className="actions">
          <span className="spacer" />
          <button disabled={busy} onClick={onCancel}>
            중단
          </button>
        </div>
      </div>
    </section>
  );
}
