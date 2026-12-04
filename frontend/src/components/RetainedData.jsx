import { useState, useEffect } from 'react'
import { api } from '../api'
import { InboxIcon, RefreshIcon, TrashIcon } from './Icons'

const POLICY_LABELS = {
  immediate: '다운로드 10분 후',
  1: '마지막 작업 1일 후',
  3: '마지막 작업 3일 후',
  7: '마지막 작업 7일 후',
  never: '자동 삭제 안 함',
}

// 작업 번호(20261203_232811_71a2)를 사람이 읽는 날짜로 바꾼다
function jobTitle(id) {
  const m = /^(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})/.exec(id)
  return m ? `${Number(m[2])}월 ${Number(m[3])}일 ${m[4]}:${m[5]}` : id
}
// 달력 기준으로 오늘 · 어제 · N일 전. 작업 번호에서 날짜를 못 읽으면 경과 일수를 쓴다
function ageText(id, days) {
  const m = /^(\d{4})(\d{2})(\d{2})_/.exec(id)
  const diff = m
    ? Math.round(
        (new Date().setHours(0, 0, 0, 0) -
          new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]))) /
          86400000,
      )
    : Math.floor(days)
  if (diff <= 0) return '오늘'
  if (diff === 1) return '어제'
  return `${diff}일 전`
}

const POLICY_CONFIRMS = {
  immediate: '즉시 삭제 정책을 적용합니다.\nzip·통합본을 처음 다운로드하고 10분이 지나면 다시 열 수 없습니다.\n다운로드하지 않은 작업은 마지막 활동 24시간 뒤에 지워집니다. 계속할까요?',
  never: '작업 데이터를 자동으로 지우지 않습니다.\n개인정보가 든 원본·작업 DB·결과 파일이 이 PC에 계속 남습니다. 직접 지워야 합니다. 계속할까요?',
}

async function savePolicy(policy) {
  const res = await fetch('api/settings/retention', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ policy }),
  })
  if (!res.ok) {
    let detail = res.statusText
    try { detail = (await res.json()).detail || detail } catch { /* 본문이 JSON 이 아니면 상태 텍스트 */ }
    throw new Error(typeof detail === 'string' ? detail : '보관 정책을 바꾸지 못했습니다')
  }
  return res.json()
}

function policyText(data) {
  if (data.policy === 'immediate') return ' 즉시 삭제 정책: zip·통합본을 처음 다운로드하고 10분 뒤(다운로드하지 않으면 마지막 활동 24시간 뒤) 자동으로 지워집니다.'
  if (data.policy === 'never') return ''
  return ` 마지막 활동 후 보관 기간 ${data.retain_days}일이 지나면 자동으로 지워집니다.`
}

export default function RetainedData() {
  const [data, setData] = useState(null)
  const [msg, setMsg] = useState('')

  const load = () => api.retained().then(setData).catch(() => {})
  useEffect(() => { load() }, [])

  const purgeOne = async (id) => {
    if (!window.confirm(`작업 ${id}의 원본·결과 파일을 지웁니다.\n되돌릴 수 없습니다. 계속할까요?`)) return
    try {
      const r = await api.purge(id)
      setMsg(`${r.removed.length}개 항목을 지웠습니다`)
      load()
    } catch (e) { setMsg(`삭제 실패: ${e.message}`) }
  }

  const changePolicy = async (e) => {
    const next = e.target.value
    if (POLICY_CONFIRMS[next] && !window.confirm(POLICY_CONFIRMS[next])) {
      e.target.value = data?.policy ?? '7'
      return
    }
    try {
      const r = await savePolicy(next)
      setMsg(r.sweep?.purged ? `보관 정책을 바꾸고 작업 ${r.sweep.purged}개를 지웠습니다` : '보관 정책을 바꿨습니다')
      load()
    } catch (err) {
      setMsg(`정책 변경 실패: ${err.message}`)
      e.target.value = data?.policy ?? '7'
    }
  }

  const purgeAll = async () => {
    if (!window.confirm('보관 중인 작업 데이터를 전부 지웁니다.\n처리 기록은 남습니다. 되돌릴 수 없습니다. 계속할까요?')) return
    try {
      const r = await api.purgeAll()
      setMsg(`작업 ${r.jobs.length}개, 파일 ${r.files}개를 지웠습니다`)
      load()
    } catch (e) { setMsg(`삭제 실패: ${e.message}`) }
  }

  return (
    <div className="retain">
      <h3>
        보관 중인 작업
        {data ? ` · ${data.items.length}건 (${fmtBytes(data.total_bytes)})` : ''}
      </h3>

      <p className="sub">
        작업 데이터에는 <strong>개인정보가 들어 있습니다.</strong>
        {data ? policyText(data) : ''}
      </p>

      {data && (
        <label className="retain-policy">
          자동 삭제
          <select value={data.policy} onChange={changePolicy}>
            {(data.policies || Object.keys(POLICY_LABELS)).map((p) => (
              <option key={p} value={p}>{POLICY_LABELS[p] || p}</option>
            ))}
          </select>
        </label>
      )}
      {data?.warning && <div className="banner">{data.warning}</div>}
      {data?.purge_failed > 0 && <p className="sub">삭제 실패 {data.purge_failed}건 — 다음 정리 때 다시 시도합니다.</p>}

      {msg && <div className="banner">{msg}</div>}

      {data?.items?.length ? (
        <>
          <table className="list">
            <thead>
              <tr><th>작업</th><th className="num">용량</th><th>보관 내용</th><th className="num" /></tr>
            </thead>
            <tbody>
              {data.items.map((it) => (
                <tr key={it.job_id}>
                  <td>
                    <strong>{jobTitle(it.job_id)}</strong>
                    <div className="sub" title={it.job_id}>{ageText(it.job_id, it.age_days)}</div>
                  </td>
                  <td className="num">{fmtBytes(it.bytes)}</td>
                  <td className="sub">
                    {[it.has_work_db && '작업 내용', it.has_outputs && '결과 파일'].filter(Boolean).join(' · ')}
                  </td>
                  <td className="num">
                    <div className="row-actions">
                      {it.legacy
                        ? <span className="sub">이전 버전 · 삭제만 가능</span>
                        : <a className="button-link" href={`?review_job=${encodeURIComponent(it.job_id)}`}>열기</a>}
                      <button
                        type="button"
                        className="icon-button danger"
                        title="이 작업 지우기"
                        aria-label={`${jobTitle(it.job_id)} 작업 지우기`}
                        onClick={() => purgeOne(it.job_id)}
                      >
                        <TrashIcon />
                      </button>
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          <div className="actions">
            <button type="button" className="icon-button" title="목록 새로고침" aria-label="목록 새로고침" onClick={load}>
              <RefreshIcon />
            </button>
            <span className="spacer" />
            <button type="button" className="danger-button" onClick={purgeAll}>
              <TrashIcon /> 전체 삭제
            </button>
          </div>
        </>
      ) : (
        data ? (
          <div className="empty-state">
            <InboxIcon />
            <strong>보관 중인 작업이 없습니다</strong>
            <span className="sub">마스킹한 작업은 여기에 모이고, 설정한 기간이 지나면 지워집니다.</span>
          </div>
        ) : (
          <p className="sub">불러오는 중…</p>
        )
      )}
    </div>
  )
}

function fmtBytes(n) {
  if (!n) return '0B'
  if (n < 1024) return `${n}B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(0)}KB`
  return `${(n / 1024 / 1024).toFixed(1)}MB`
}
