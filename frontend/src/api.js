// 백엔드 호출. 모두 같은 출처(127.0.0.1)로만 나간다.

// 서버가 꺼졌거나 연결이 끊기면 브라우저는 영어 'Failed to fetch' 만 던진다. 사람이 읽을 문장으로 바꾼다.
export const NETWORK_ERROR =
  '서버에 연결하지 못했습니다. 프로그램이 켜져 있는지 확인한 뒤 다시 시도해 주세요.'
function fetch(...args) {
  return globalThis.fetch(...args).catch((e) => {
    if (e?.name === 'AbortError') throw e
    throw new Error(NETWORK_ERROR)
  })
}

async function json(res) {
  if (!res.ok) {
    let detail = res.statusText
    try {
      const body = await res.json()
      detail = body.detail?.message || body.detail || detail
    } catch {
      /* 본문이 JSON이 아니면 상태 텍스트를 쓴다 */
    }
    const error = new Error(typeof detail === 'string' ? detail : '요청을 처리하지 못했습니다. 입력 내용을 확인하고 다시 시도해 주세요.')
    error.status = res.status
    throw error
  }
  return res.json()
}

function form(obj) {
  const fd = new FormData()
  for (const [k, v] of Object.entries(obj)) fd.append(k, String(v))
  return fd
}

export function supportsWorkflow(health) {
  return health?.workflow_api_version >= 1 && health?.capabilities?.column_actions === true &&
    health?.capabilities?.review_confirmation === true && health?.capabilities?.download_validation === true
}

export function assertWorkflowSupport(health) {
  if (!supportsWorkflow(health)) {
    throw new Error('화면과 처리 서버의 버전이 다릅니다. 백엔드 서버를 다시 실행한 뒤 파일을 다시 분석해 주세요. 현재 서버는 열별 전체 마스킹과 다운로드 검증을 지원하지 않습니다.')
  }
  if (health.capabilities.column_action_scopes !== true) {
    throw new Error('파일·시트별 열 선택을 적용하려면 처리 서버를 다시 실행해야 합니다. Start-Web.ps1 -Restart로 재시작해 주세요.')
  }
}

export const api = {
  reviewGrid: (id, file, sheet) => fetch(`api/jobs/${id}/review/grid?${new URLSearchParams({ file, ...(sheet ? { sheet } : {}) })}`).then(json),
  gridOriginals: (id, params) => fetch(`api/jobs/${id}/review/grid/originals?${new URLSearchParams(params)}`).then(json),
  gridOriginal: (id, cell) => fetch(`api/jobs/${id}/review/grid/original?${new URLSearchParams(cell)}`).then(json),
  editGrid: (id, edit) => fetch(`api/jobs/${id}/review/grid/edit`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(edit) }).then(json),
  validateReview: id => fetch(`api/jobs/${id}/review/validate`, { method: 'POST' }).then(json),
  health: () => fetch('api/health').then(json),
  // 프로그램 종료. 사용자 지정 머리글은 다른 웹페이지가 몰래 종료시키지 못하게 하는 장치다.
  shutdown: (force = false) => fetch(`api/shutdown${force ? '?force=true' : ''}`, { method: 'POST', headers: { 'X-VOC-Action': 'shutdown' } }).then(json),

  engines: () => fetch('api/engines').then(json),

  // 1단계 — 올리고 열 판정만 받는다. 아직 처리하지 않는다
  createPlan: (files) => {
    const fd = new FormData()
    for (const f of files) fd.append('files', f, f.name)
    return fetch('api/plans', { method: 'POST', body: fd }).then(json)
  },

  // 2단계 — 판정을 조정해 실행한다
  startJob: ({ planId, overrides = [], columnActions, engine = '', maskStyle = 'token' }) => {
    const fd = new FormData()
    fd.append('plan_id', planId)
    fd.append('engine', engine)
    fd.append('mask_style', maskStyle)
    fd.append('overrides', JSON.stringify(overrides))
    if (columnActions !== undefined) fd.append('column_actions', JSON.stringify(columnActions))
    return fetch('api/jobs', { method: 'POST', body: fd }).then(json)
  },

  job: (id) => fetch(`api/jobs/${id}`).then(json),
  columns: (id) => fetch(`api/jobs/${id}/columns`).then(json),
  review: (id) => fetch(`api/jobs/${id}/review?limit=500`).then(json),
  cancel: (id) => fetch(`api/jobs/${id}/cancel`, { method: 'POST' }).then(json),
  resume: (id) => fetch(`api/jobs/${id}/resume`, { method: 'POST' }).then(json),

  // 진행률을 서버가 밀어준다. 연결이 안 되면 호출한 쪽에서 폴링으로 돌아간다
  eventsUrl: (id) => `api/jobs/${id}/events`,

  // 보관 중인 작업 데이터 (개인정보가 남아 있는 것)
  retained: () => fetch('api/data').then(json),
  purge: (id) => fetch(`api/jobs/${id}/data`, { method: 'DELETE' }).then(json),
  purgeAll: () => fetch('api/data', { method: 'DELETE' }).then(json),

  // 검수 (M3)
  piiTypes: () => fetch('api/pii-types').then(json),
  reviewSummary: (id) => fetch(`api/jobs/${id}/review/summary`).then(json),
  reviewRows: (id, {
    file = null, sheet = '', columns = [], mustReview = false,
    limit = 100, offset = 0,
  } = {}) => {
    const q = new URLSearchParams({ limit: String(limit), offset: String(offset) })
    if (file != null) q.set('file', String(file))
    if (sheet) q.set('sheet', sheet)
    if (columns.length) q.set('columns', columns.join(','))
    if (mustReview) q.set('priority', 'true')
    return fetch(`api/jobs/${id}/review/rows?${q}`).then(json)
  },
  reviewDetail: (id, cellId, flag = 'flagged', file = null) => {
    const q = new URLSearchParams({ flag })
    if (file != null) q.set('file', String(file))
    return fetch(`api/jobs/${id}/review/cells/${cellId}?${q}`).then(json)
  },

  addSpan: (id, cellId, start, end, type) =>
    fetch(`api/jobs/${id}/review/cells/${cellId}/spans`, {
      method: 'POST', body: form({ start, end, type }),
    }).then(json),
  releaseSpan: (id, spanId) =>
    fetch(`api/jobs/${id}/review/spans/${spanId}`, { method: 'DELETE' }).then(json),
  restoreSpan: (id, spanId) =>
    fetch(`api/jobs/${id}/review/spans/${spanId}/restore`, { method: 'POST' }).then(json),
  retypeSpan: (id, spanId, type) =>
    fetch(`api/jobs/${id}/review/spans/${spanId}/type`, {
      method: 'POST', body: form({ type }),
    }).then(json),
  // 검수 수정을 최종 산출물에 반영한다
  rebuild: (id) => fetch(`api/jobs/${id}/rebuild`, { method: 'POST' }).then(json),
  confirmReview: (id, cellId, revision) => fetch(`api/jobs/${id}/review/cells/${cellId}/confirm`, { method: 'POST', body: form({ revision }) }).then(json),
  validate: (id) => fetch(`api/jobs/${id}/validate`, { method: 'POST' }).then(json),

  previewFile: (id, idx) => fetch(`api/jobs/${id}/preview/file/${idx}`).then(json),
  previewCombined: (id) => fetch(`api/jobs/${id}/preview/combined`).then(json),
  dlFile: (id, idx) => `api/jobs/${id}/download/file/${idx}`,
  dlCombined: (id) => `api/jobs/${id}/download/combined`,
  dlZip: (id) => `api/jobs/${id}/download`,
}
