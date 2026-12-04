import { useRef, useState } from 'react'
import useDialogFocus from './useDialogFocus'
import RetainedData from './RetainedData'
import { FolderIcon, PowerIcon } from './Icons'
import { api } from '../api'

const STEPS = ['파일 올리기', '열 선택', '결과 확인']

// 설정(보관 중인 작업 데이터)은 평소에 보이지 않게 두고 헤더의 버튼으로만 연다.
function SettingsDialog({ onClose }) {
  const ref = useRef(null)
  useDialogFocus(ref, onClose)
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
        aria-labelledby="settings-title"
        className="dialog settings-dialog"
      >
        <div className="dialog-head">
          <h2 id="settings-title">데이터 관리</h2>
          <button onClick={onClose}>닫기</button>
        </div>
        <RetainedData />
      </div>
    </div>
  )
}

// 프로그램 종료. 처리 중인 작업이 있으면 한 번 더 확인하고, 끝나면 창을 닫아도 된다고 알린다.
function ShutdownDialog({ onClose }) {
  const ref = useRef(null)
  const [phase, setPhase] = useState('confirm') // confirm | busy | working | done
  // 종료하는 중에는 Esc 로 창을 닫지 않는다(끝났다는 안내 화면을 놓치지 않게)
  useDialogFocus(ref, () => phase !== 'working' && onClose())
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')

  const stop = async (force) => {
    setPhase('working')
    setError('')
    try {
      await api.shutdown(force)
      setPhase('done')
    } catch (e) {
      if (e.status === 409) {
        setMessage(e.message)
        setPhase('busy')
      } else {
        setError(e.message)
        setPhase('confirm')
      }
    }
  }

  if (phase === 'done') {
    return (
      <div className="shutdown-done" role="status">
        <h1>프로그램이 종료되었습니다</h1>
        <p>이 브라우저 창은 닫으셔도 됩니다.</p>
        <p className="sub">다시 쓰려면 시작 메뉴에서 &lsquo;민원 개인정보 마스킹&rsquo;을 실행해 주세요.</p>
      </div>
    )
  }
  return (
    <div
      className="dialog-backdrop"
      onMouseDown={(e) => e.target === e.currentTarget && phase !== 'working' && onClose()}
    >
      <div
        ref={ref}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        aria-labelledby="shutdown-title"
        className="dialog shutdown-dialog"
      >
        <div className="dialog-head">
          <h2 id="shutdown-title">프로그램 종료</h2>
        </div>
        {phase === 'busy' ? (
          <p>{message} 그래도 종료할까요?</p>
        ) : (
          <p>
            프로그램을 종료합니다. 다운로드하지 않은 결과가 있으면 먼저 내려받아 주세요.
            작업 데이터는 이 PC 안에 남아 있으며, 헤더의 &lsquo;데이터 관리&rsquo;에서 지울 수 있습니다.
          </p>
        )}
        {error && <div className="banner bad" role="alert">{error}</div>}
        <div className="dialog-actions">
          <button onClick={onClose} disabled={phase === 'working'}>취소</button>
          <button
            className="primary"
            onClick={() => stop(phase === 'busy')}
            disabled={phase === 'working'}
          >
            {phase === 'busy' ? '작업을 중단하고 종료' : phase === 'working' ? '종료하는 중…' : '종료'}
          </button>
        </div>
      </div>
    </div>
  )
}

export function Header() {
  const [open, setOpen] = useState(false)
  const [quit, setQuit] = useState(false)
  return (
    <header className="bar">
      <div className="brand">
        <span className="mark" aria-hidden="true">
          K
        </span>
        VOC 개인정보 마스킹 시스템
      </div>
      <div className="bar-actions">
        <button className="header-button" onClick={() => setOpen(true)}>
          <FolderIcon /> 데이터 관리
        </button>
        <button
          className="header-button icon-only"
          onClick={() => setQuit(true)}
          title="프로그램 종료"
          aria-label="프로그램 종료"
        >
          <PowerIcon />
        </button>
      </div>
      {open && <SettingsDialog onClose={() => setOpen(false)} />}
      {quit && <ShutdownDialog onClose={() => setQuit(false)} />}
    </header>
  )
}

// stage: 현재 단계(0~2), reachable: 이동할 수 있는 단계 번호 목록, onGo: 단계 클릭
export function StepIndicator({ stage, reachable = [], onGo }) {
  return (
    <nav className="steps" aria-label="작업 단계">
      {STEPS.map((label, i) => {
        const text = (
          <>
            {i < stage ? '✓' : i + 1} {label}
          </>
        )
        const go = i !== stage && reachable.includes(i)
        return (
          <span key={label} className="step-item">
            {go ? (
              <button
                className="step step-link"
                onClick={() => onGo?.(i)}
              >
                {text}
              </button>
            ) : (
              <span
                className={'step' + (i === stage ? ' on' : '')}
                aria-current={i === stage ? 'step' : undefined}
              >
                {text}
              </span>
            )}
            {i < STEPS.length - 1 && (
              <span className="step-separator" aria-hidden="true">
                ›
              </span>
            )}
          </span>
        )
      })}
    </nav>
  )
}
export function StatusIcon({ tone = 'warning', children = '!' }) {
  return (
    <span className={'status-icon ' + tone} aria-hidden="true">
      {children}
    </span>
  )
}
export function ErrorPage({
  title,
  message,
  stage,
  summary,
  onRetry,
  onBack,
  busy,
  retryLabel = '다시 시도',
  children,
}) {
  return (
    <section className="panel error-panel">
      <h2>{title}</h2>
      <div className="banner bad" role="alert">
        <strong>
          {summary ||
            (stage
              ? `${stage} 단계에서 처리가 중단되었습니다.`
              : '요청을 완료하지 못했습니다.')}
        </strong>
        <p>{message}</p>
      </div>
      {children}
      <div className="actions">
        <button disabled={busy} onClick={onBack}>
          ← 이전 단계로
        </button>
        <span className="spacer" />
        {onRetry && (
          <button className="primary" disabled={busy} onClick={onRetry}>
            {retryLabel}
          </button>
        )}
      </div>
    </section>
  )
}
