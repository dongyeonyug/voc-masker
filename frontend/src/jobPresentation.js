// 기존 API는 검증 통과·사람 검수 완료 상태를 제공하지 않는다.
// 검토 요망 0건은 개인정보 검증 통과를 뜻하지 않는다.
export function resultState(
  job,
  summary,
  { dirty = false, loading = false, error = '' } = {},
) {
  const hasOutput = job.files.some((f) => f.out && f.status === 'done')
  const workflow = summary?.workflow || job.workflow
  const needsReview =
    Number(workflow?.remaining || 0) > 0 || Number(workflow?.blocked || 0) > 0
  return {
    hasOutput,
    needsReview,
    canDownload:
      job.status === 'done' &&
      hasOutput &&
      workflow?.can_download === true &&
      !dirty &&
      !loading &&
      !error,
    label: dirty
      ? '저장된 수정 사항 반영 필요'
      : loading
        ? '결과 파일 확인 중'
        : error || !workflow
          ? '결과 파일 상태 확인 불가'
          : workflow.can_download
            ? '마스킹 결과 파일이 준비되었습니다'
            : '결과 파일 생성·검증 필요',
  }
}

export function processingPhase(job) {
  if (job.phase) return job.phase
  if (job.status === 'queued') return 'queued'
  if (job.status === 'done') return 'done'
  // 백엔드가 제공하는 단계 메시지와 작업 건수만 사용한다.
  if (/엑셀을 만드는|통합 엑셀/.test(job.message || '')) return 'writing'
  if (job.total_cells > 0) return 'masking'
  return 'reading'
}

export function formatDuration(sec) {
  if (!Number.isFinite(sec) || sec < 0) return '확인 중'
  const s = Math.round(sec)
  return s < 60 ? `${s}초` : `${Math.floor(s / 60)}분 ${s % 60}초`
}

// 서버 job.eta(초)를 "남은 시간 약 n분"으로 보여준다. 아직 계산 전(null)이면 "계산 중".
export function formatEta(sec) {
  const n = sec === null || sec === undefined || sec === '' ? NaN : Number(sec)
  if (!Number.isFinite(n) || n < 0) return '남은 시간 계산 중'
  return `남은 시간 약 ${Math.max(1, Math.ceil(n / 60))}분`
}
