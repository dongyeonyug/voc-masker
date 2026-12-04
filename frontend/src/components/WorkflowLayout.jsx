import { useRef, useState } from 'react'
import useDialogFocus from './useDialogFocus'
import RetainedData from './RetainedData'
import { FolderIcon } from './Icons'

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

export function Header() {
  const [open, setOpen] = useState(false)
  return (
    <header className="bar">
      <div className="brand">
        <span className="mark" aria-hidden="true">
          K
        </span>
        VOC 개인정보 마스킹 시스템
      </div>
      <button className="header-button" onClick={() => setOpen(true)}>
        <FolderIcon /> 데이터 관리
      </button>
      {open && <SettingsDialog onClose={() => setOpen(false)} />}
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
