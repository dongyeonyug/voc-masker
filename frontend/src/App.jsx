import { useCallback, useEffect, useRef, useState } from 'react'
import { api, assertWorkflowSupport, supportsWorkflow } from './api'
import Review from './Review'
import UploadPage from './components/UploadPage'
import ColumnCheckPage from './components/ColumnCheckPage'
import JobPage from './components/JobPage'
import DownloadDialog from './components/DownloadDialog'
import { Header, StepIndicator, ErrorPage } from './components/WorkflowLayout'

// 한 번에 올릴 수 있는 파일 수 (서버 routes.py 의 MAX_FILES 와 같은 값)
const MAX_FILES = 10
const fingerprint = (files) =>
  files.map((f) => `${f.name}:${f.size}:${f.lastModified}`).join('|')
export default function App() {
  const [health, setHealth] = useState(null),
    [files, setFiles] = useState([])
  const [maskStyle, setMaskStyle] = useState('token'),
    [plan, setPlan] = useState(null)
  const [overrides, setOverrides] = useState({}),
    [job, setJob] = useState(null)
  const [busy, setBusy] = useState(''),
    [dirty, setDirty] = useState(false)
  const [error, setError] = useState(''),
    [failure, setFailure] = useState(null)
  const [connectionError, setConnectionError] = useState(''),
    [dragging, setDragging] = useState(false)
  const [view, setView] = useState('upload')
  const [editing, setEditing] = useState(false)
  const inputRef = useRef(null),
    busyRef = useRef(false),
    titleRef = useRef(null)
  const jobPlanId = useRef(null),
    planFiles = useRef(''),
    groupState = useRef(''),
    reviewState = useRef({}),
    guard = useRef(null)
  const current = useRef({})
  current.current = { plan, job, view }
  const navigate = useCallback((next, replace = false) => {
    if (guard.current && !guard.current()) return
    const url = new URL(window.location.href)
    url.searchParams.set('view', next)
    if (current.current.job?.id)
      url.searchParams.set('review_job', current.current.job.id)
    window.history[replace ? 'replaceState' : 'pushState'](
      { vocView: next },
      '',
      url,
    )
    setView(next)
  }, [])
  useEffect(() => {
    api
      .health()
      .then(setHealth)
      .catch((e) => setError(`서버 연결 확인 실패: ${e.message}`))
    const url = new URL(window.location.href),
      saved =
        url.searchParams.get('review_job') ||
        sessionStorage.getItem('voc-grid-job')
    window.history.replaceState({ vocView: 'upload' }, '', url)
    if (saved)
      api
        .job(saved)
        .then((j) => {
          setJob(j)
          const requested = url.searchParams.get('view')
          const next =
            j.status === 'done'
              ? requested === 'download' && j.workflow?.can_download
                ? 'download'
                : 'review'
              : 'processing'
          const restored = new URL(window.location.href)
          restored.searchParams.set('review_job', j.id)
          restored.searchParams.set('view', next)
          window.history.replaceState({ vocView: next }, '', restored)
          setView(next)
        })
        .catch(() => {
          sessionStorage.removeItem('voc-grid-job')
          setError(
            '이전 작업을 불러올 수 없습니다. 서버 재시작 또는 데이터 파기 후에는 파일을 다시 업로드해 주세요.',
          )
        })
    const pop = () => {
      const state = current.current
      if (guard.current && !guard.current()) {
        const url = new URL(window.location.href)
        url.searchParams.set('view', state.view)
        window.history.pushState({ vocView: state.view }, '', url)
        return
      }
      let target =
        new URL(window.location.href).searchParams.get('view') || 'upload'
      if (
        ![
          'upload',
          'columns',
          'processing',
          'review',
          'download',
          'failure',
        ].includes(target)
      )
        target = 'upload'
      if (target === 'columns' && !state.plan)
        target = state.job ? 'review' : 'upload'
      if (['processing', 'review', 'download'].includes(target) && !state.job)
        target = state.plan ? 'columns' : 'upload'
      setView(target)
    }
    window.addEventListener('popstate', pop)
    return () => window.removeEventListener('popstate', pop)
  }, [])
  useEffect(() => {
    if (!job?.id) return
    sessionStorage.setItem('voc-grid-job', job.id)
    const url = new URL(window.location.href)
    url.searchParams.set('review_job', job.id)
    window.history.replaceState({ vocView: view }, '', url)
  }, [job?.id])
  const jobId = job?.id,
    live = !!job && !['done', 'failed', 'cancelled'].includes(job.status)
  useEffect(() => {
    if (!jobId || !live) return
    let active = true,
      timer,
      polling = false,
      es
    const accept = (value) => {
      if (active) {
        setJob(value)
        setConnectionError('')
      }
    }
    const poll = async () => {
      try {
        accept(await api.job(jobId))
      } catch (e) {
        if (active)
          setConnectionError(
            `진행 상황 확인 실패: ${e.message}. 서버 연결을 다시 확인하고 있습니다.`,
          )
      }
      if (active) timer = setTimeout(poll, 1000)
    }
    const fallback = () => {
      es?.close()
      if (active && !polling) {
        polling = true
        poll()
      }
    }
    try {
      es = new EventSource(api.eventsUrl(jobId))
      es.onmessage = (e) => {
        try {
          accept(JSON.parse(e.data))
        } catch {}
      }
      es.addEventListener('end', fallback)
      es.onerror = fallback
    } catch {
      fallback()
    }
    return () => {
      active = false
      es?.close()
      clearTimeout(timer)
    }
  }, [jobId, live])
  useEffect(() => {
    if (job?.status === 'done' && view === 'processing')
      navigate('review', true)
  }, [job?.status, view, navigate])
  useEffect(() => {
    titleRef.current?.focus()
  }, [view])
  const addFiles = useCallback(
    (list) => {
      if (busyRef.current) return
      const incoming = Array.from(list),
        valid = (f) =>
          /\.(xlsx|xlsm)$/i.test(f.name) &&
          f.size > 0 &&
          f.size <= 200 * 1024 * 1024
      const good = incoming.filter(valid),
        bad = incoming.filter((f) => !valid(f))
      const names = new Set(files.map((f) => f.name))
      const fresh = good.filter((f) => {
        if (names.has(f.name)) return false
        names.add(f.name)
        return true
      })
      const room = Math.max(0, MAX_FILES - files.length)
      const added = fresh.slice(0, room),
        over = fresh.slice(room)
      setFiles([...files, ...added])
      const notes = []
      if (bad.length)
        notes.push(
          `파일을 추가하지 못했습니다: ${bad.map((f) => f.name).join(', ')}. 내용이 있는 .xlsx 또는 .xlsm 파일이며 파일당 200MB 이하여야 합니다.`,
        )
      if (over.length)
        notes.push(
          `한 번에 올릴 수 있는 파일은 ${MAX_FILES}개까지입니다. 추가하지 못한 파일: ${over.map((f) => f.name).join(', ')}. 나누어 올려 주세요.`,
        )
      setError(notes.join(' '))
    },
    [files],
  )
  const makePlan = async (force = false) => {
    if (busyRef.current || !files.length) return
    if (!force && plan && planFiles.current === fingerprint(files)) {
      setFailure(null)
      navigate('columns')
      return
    }
    if (live) {
      setError(
        '현재 작업이 처리 중입니다. 처리가 끝난 뒤 다른 파일을 분석해 주세요.',
      )
      return
    }
    busyRef.current = true
    setError('')
    setBusy('파일을 읽고 처리할 열을 확인하고 있습니다…')
    try {
      const server = await api.health()
      setHealth(server)
      assertWorkflowSupport(server)
      const value = await api.createPlan(files)
      if (
        !value.groups.every((g) =>
          g.columns.every(
            (c) =>
              ['full', 'partial', 'keep'].includes(c.recommended_mode) &&
              typeof c.pii_type === 'string',
          ),
        )
      )
        throw new Error(
          '열 추천 정보를 받지 못했습니다. 처리 서버를 다시 실행하고 파일을 다시 분석해 주세요.',
        )
      if (!value.files.some((f) => f.ok))
        throw new Error(
          value.files
            .map((f) => `${f.name}: ${f.error || '파일을 읽지 못했습니다'}`)
            .join(' · '),
        )
      // A server group shares inference; the UI keeps independent policy for every file/sheet.
      const scoped = {
        ...value,
        groups: value.groups.flatMap((g) =>
          g.members.map((m) => ({
            ...g,
            sourceGroup: g.gid,
            gid: `${g.gid}:${m.file_idx}:${encodeURIComponent(m.sheet)}`,
            members: [m],
          })),
        ),
      }
      setPlan(scoped)
      planFiles.current = fingerprint(files)
      groupState.current = ''
      setOverrides(
        Object.fromEntries(
          scoped.groups.flatMap((g) =>
            g.columns.map((c) => [
              `${g.gid}|${c.col_key}`,
              { mode: c.recommended_mode, pii_type: c.pii_type },
            ]),
          ),
        ),
      )
      setFailure(null)
      navigate('columns')
      if (value.rejected?.length)
        setError(
          value.rejected.map((f) => `${f.name}: ${f.reason}`).join(' · '),
        )
    } catch (e) {
      setFailure({
        stage: '파일 읽기·열 판정',
        message: e.message,
        retry: 'plan',
      })
      navigate('failure')
    } finally {
      busyRef.current = false
      setBusy('')
    }
  }
  const start = async () => {
    if (busyRef.current || !plan || live) return
    busyRef.current = true
    setError('')
    setBusy('마스킹 작업을 시작하고 있습니다…')
    try {
      const server = await api.health()
      setHealth(server)
      assertWorkflowSupport(server)
      const list = Object.entries(overrides).map(([key, policy]) => {
        const [gid, col_key] = key.split('|'),
          group = plan.groups.find((g) => g.gid === gid),
          member = group.members[0]
        return {
          group: group.sourceGroup || gid,
          file_idx: member.file_idx,
          sheet: member.sheet,
          col_key,
          ...policy,
        }
      })
      const result = await api.startJob({
        planId: plan.plan_id,
        columnActions: list,
        maskStyle,
      })
      if (
        result.job.column_actions?.length !==
        plan.groups.reduce((n, g) => n + g.columns.length * g.members.length, 0)
      )
        throw new Error(
          '서버가 선택한 처리 방식을 확인하지 못했습니다. 결과를 다운로드할 수 없습니다.',
        )
      setJob(result.job)
      jobPlanId.current = plan.plan_id
      setDirty(false)
      reviewState.current = {}
      setFailure(null)
      navigate('processing')
    } catch (e) {
      setFailure({
        stage: '개인정보 가리기 시작',
        message:
          e.status === 404 || e.status === 410
            ? '파일 분석 정보가 만료되었습니다. 다시 시도하면 선택한 파일을 재분석합니다. 열 선택을 확인한 후 다시 시작해 주세요.'
            : e.message,
        retry: e.status === 404 || e.status === 410 ? 'plan' : 'start',
      })
      navigate('failure')
    } finally {
      busyRef.current = false
      setBusy('')
    }
  }
  const act = async (fn, label) => {
    if (busyRef.current) return
    busyRef.current = true
    setBusy(`${label} 요청 중…`)
    setError('')
    try {
      await fn()
      setJob(await api.job(job.id))
    } catch (e) {
      setError(`${label} 요청 실패: ${e.message}`)
    } finally {
      busyRef.current = false
      setBusy('')
    }
  }
  const backColumns = () => {
    if (plan) navigate('columns')
    else {
      setError(
        '이 작업은 서버에서 복원되었습니다. 원본 파일 선택 정보는 현재 탭에 없어 열을 변경하려면 원본 파일을 다시 선택해야 합니다. 기존 결과와 수정 내용은 유지됩니다.',
      )
      navigate('upload')
    }
  }
  const existing = () =>
    navigate(job?.status === 'done' ? 'review' : 'processing')
  const download = async (latest) => {
    setJob(latest)
    setDirty(false)
    navigate('download')
  }
  // 단계: 0 파일 올리기 · 1 열 선택 · 2 결과 확인(처리 중·검토·다운로드 포함)
  // 실패 화면은 실패한 단계에 맞춰 표시한다(파일 읽기 실패 → 1단계, 시작 실패 → 2단계)
  const stage =
    view === 'upload'
      ? 0
      : view === 'columns'
        ? 1
        : view === 'failure' && failure
          ? failure.stage === '파일 읽기·열 판정'
            ? 0
            : 1
          : 2
  const reachable = [
    0,
    ...(plan ? [1] : []),
    ...(job && view !== 'failure' ? [2] : []),
  ]
  const goStage = (i) => {
    if (i === 0) navigate('upload')
    else if (i === 1) backColumns()
    else existing()
  }
  const title = {
    upload: '파일 올리기',
    columns: '마스킹할 열 선택',
    processing:
      job?.status === 'failed' || job?.status === 'cancelled'
        ? '처리하지 못했습니다'
        : '마스킹 중',
    review: '마스킹 결과 확인',
    download: '다운로드',
    failure: '처리하지 못했습니다',
  }[view]
  return (
    <div
      className={`app view-${view}${reachable.length > 1 ? ' has-progress' : ''}`}
    >
      <a className="skip-link" href="#workspace">
        본문으로 이동
      </a>
      <Header />
      <div className="page-intro">
        <StepIndicator stage={stage} reachable={reachable} onGo={goStage} />
        <h1 className="sr-only" ref={titleRef} tabIndex={-1}>
          {view === 'review' && editing ? '마스킹 내용 수정' : title}
        </h1>
      </div>
      <div className="global-messages">
        {health &&
          (!supportsWorkflow(health) ||
            health.capabilities.column_action_scopes !== true) && (
            <div className="banner bad" role="alert">
              처리 서버를 업데이트해야 합니다. 백엔드를 다시 실행한 뒤 파일을
              다시 분석해 주세요.
            </div>
          )}
        {health?.problems?.map((p, i) => (
          <div key={i} className="banner bad" role="alert">
            {p}
          </div>
        ))}
        {health?.engine?.name === 'regex-dummy' && <div className="banner warn" role="status">실제 모델 없이 규칙 기반 더미 엔진으로 처리합니다. 결과를 반드시 검수해 주세요.</div>}
        {error && (
          <div className="banner bad" role="alert">
            {error}
            <button className="text-button" onClick={() => setError('')}>
              닫기
            </button>
          </div>
        )}
        {connectionError && (
          <div className="banner warn" role="status">
            {connectionError}
          </div>
        )}
        {busy && (
          <div className="banner" role="status">
            {busy}
          </div>
        )}
      </div>
      <main id="workspace" aria-busy={!!busy}>
        <div hidden={view !== 'upload'}>
          <UploadPage
            files={files}
            setFiles={setFiles}
            addFiles={addFiles}
            dragging={dragging}
            setDragging={setDragging}
            inputRef={inputRef}
            onNext={() => makePlan()}
            busy={!!busy}
          />
        </div>
        {plan && (
          <div hidden={view !== 'columns'}>
            <ColumnCheckPage
              key={plan.plan_id}
              plan={plan}
              overrides={overrides}
              setOverrides={setOverrides}
              onStart={start}
              existingJob={jobPlanId.current === plan.plan_id ? job : null}
              maskStyle={maskStyle}
              setMaskStyle={setMaskStyle}
              locked={live}
              busy={!!busy}
              groupState={groupState}
            />
          </div>
        )}
        {job?.status === 'done' && (
          <div
            hidden={!['review', 'download'].includes(view)}
            inert={view === 'download' ? '' : undefined}
          >
            <Review
              key={job.id}
              job={job}
              visible={['review', 'download'].includes(view)}
              stateRef={reviewState}
              guardRef={guard}
              onEdited={() => setDirty(true)}
              onEditing={setEditing}
              onDownload={download}
            />
          </div>
        )}
        {job?.status === 'done' && view === 'download' && (
          <DownloadDialog
            job={job}
            dirty={dirty}
            onClose={() => navigate('review')}
            onReview={() => navigate('review')}
          />
        )}
        {job && view === 'processing' && job.status !== 'done' && (
          <JobPage
            job={job}
            busy={!!busy}
            onRetry={() => {
              if (plan) {
                navigate('columns')
                setError('열 선택을 확인한 뒤 새 작업으로 재처리해 주세요.')
              } else navigate('upload')
            }}
            onCancel={() => act(() => api.cancel(job.id), '작업 중단')}
            onResume={() => act(() => api.resume(job.id), '작업 재개')}
            onBack={backColumns}
          />
        )}
        {view === 'failure' && failure && (
          <ErrorPage
            title="파일 처리 요청에 실패했습니다"
            message={failure.message}
            stage={failure.stage}
            busy={!!busy}
            onRetry={failure.retry === 'plan' ? () => makePlan(true) : start}
            onBack={() => navigate(plan ? 'columns' : 'upload')}
          />
        )}
      </main>
    </div>
  )
}
