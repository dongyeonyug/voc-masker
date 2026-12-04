import { useEffect, useRef, useState } from 'react'
import { columnName } from '../columnLabels'
import { api } from '../api'
const MODES = {
  full: '열 전체 가리기',
  partial: '내용 속 개인정보만 가리기',
  keep: '그대로 두기',
}
// 'exclude' 는 시트 전체를 처리하지 않는 상태(화면에서 시트 단위로만 고른다)
const isOff = (mode) => mode === 'keep' || mode === 'exclude'
export default function ColumnCheckPage({
  plan,
  overrides,
  setOverrides,
  onStart,
  existingJob,
  maskStyle,
  setMaskStyle,
  busy,
  locked,
  groupState,
}) {
  const groups = plan.groups || []
  const [groupId, setGroupId] = useState(groupState?.current || groups[0]?.gid)
  const [types, setTypes] = useState([])
  const [reprocess, setReprocess] = useState(false)
  const lastModes = useRef({})
  const allRef = useRef(null)
  useEffect(() => {
    api
      .piiTypes()
      .then((d) => setTypes(d.types))
      .catch(() => {})
  }, [])
  const group = groups.find((g) => g.gid === groupId) || groups[0]
  const missing = groups.some((g) =>
    g.columns.some(
      (c) => !Object.hasOwn(MODES, c.recommended_mode) || !c.pii_type,
    ),
  )
  const policy = (g, c) =>
    overrides[`${g.gid}|${c.col_key}`] || {
      mode: c.recommended_mode || 'keep',
      pii_type: c.pii_type || 'name',
    }
  const sheetOff = (g) =>
    !!g.columns.length && g.columns.every((c) => policy(g, c).mode === 'exclude')
  // 시트 제외: 켜면 모든 열을 'exclude' 로, 끄면 제외하기 전 선택으로 되돌린다
  const toggleSheet = (g, off) =>
    setOverrides((prev) => {
      const next = { ...prev }
      for (const c of g.columns) {
        const k = `${g.gid}|${c.col_key}`,
          old = policy(g, c)
        if (off) {
          if (old.mode !== 'exclude') lastModes.current[`off|${k}`] = old.mode
          next[k] = { ...old, mode: 'exclude' }
        } else {
          next[k] = {
            ...old,
            mode: lastModes.current[`off|${k}`] || c.recommended_mode || 'keep',
          }
        }
      }
      return next
    })
  const change = (g, c, values) =>
    setOverrides((prev) => ({
      ...prev,
      [`${g.gid}|${c.col_key}`]: { ...policy(g, c), ...values },
    }))
  const toggle = (c, selected) => {
    const k = `${group.gid}|${c.col_key}`,
      old = policy(group, c)
    if (!isOff(old.mode)) lastModes.current[k] = old.mode
    change(group, c, {
      mode: selected
        ? lastModes.current[k] ||
          (c.recommended_mode === 'keep' ? 'partial' : c.recommended_mode)
        : 'keep',
    })
  }
  const chosen =
    group?.columns.filter((c) => !isOff(policy(group, c).mode)).length || 0
  const count = groups.reduce(
    (n, g) => n + g.columns.filter((c) => !isOff(policy(g, c).mode)).length,
    0,
  )
  useEffect(() => {
    if (allRef.current)
      allRef.current.indeterminate = chosen > 0 && chosen < group.columns.length
  }, [chosen, group])
  const selectAll = (selected) =>
    setOverrides((prev) => {
      const next = { ...prev }
      for (const c of group.columns) {
        const k = `${group.gid}|${c.col_key}`,
          old = policy(group, c)
        if (!isOff(old.mode)) lastModes.current[k] = old.mode
        next[k] = {
          ...old,
          mode: selected
            ? lastModes.current[k] ||
              (c.recommended_mode === 'keep' ? 'partial' : c.recommended_mode)
            : 'keep',
        }
      }
      return next
    })
  const disabled = busy || locked || missing
  const off = group ? sheetOff(group) : false
  const offCount = groups.filter(sheetOff).length
  return (
    <section className="column-select-panel" aria-label="열 선택">
      {missing && (
        <div className="banner bad" role="alert">
          추천 정보가 없습니다. 서버를 다시 실행하고 파일을 다시 분석해 주세요.
        </div>
      )}
      {group?.form_mismatch && <p className="warning">‘제목’·‘질문’ 열을 찾지 못해, 열의 내용을 보고 가릴 열을 추천했습니다. 선택한 열이 맞는지 확인해 주세요.</p>}
      {plan.files.some((f) => !f.ok) && (
        <div className="banner bad" role="alert">
          {plan.files
            .filter((f) => !f.ok)
            .map((f) => `${f.name}: ${f.error}`)
            .join(' · ')}
          <p>
            읽지 못한 파일은 ‘파일 올리기’ 단계에서 제외하면 나머지 파일로
            이어서 진행할 수 있습니다.
          </p>
        </div>
      )}
      <div className="column-file-info">
        <div>
          {groups.length > 1 && (
            <label>
              파일·시트 양식{' '}
              <select
                aria-label="파일·시트 양식"
                value={group?.gid}
                onChange={(e) => {
                  setGroupId(e.target.value)
                  if (groupState) groupState.current = e.target.value
                }}
              >
                {groups.map((g, i) => (
                  <option key={g.gid} value={g.gid}>
                    양식 {i + 1} ·{' '}
                    {g.members.map((m) => `${m.file}/${m.sheet}`).join(', ')}
                    {sheetOff(g) ? ' (처리 안 함)' : ''}
                  </option>
                ))}
              </select>
            </label>
          )}
          {groups.length === 1 && (
            <strong>
              {group?.members.map((m) => `${m.file} / ${m.sheet}`).join(' · ')}
            </strong>
          )}
        </div>
      </div>
      <label className={'sheet-skip' + (off ? ' on' : '')}>
        <input
          type="checkbox"
          disabled={disabled}
          checked={off}
          onChange={(e) => toggleSheet(group, e.target.checked)}
        />
        <span>
          <strong>이 시트는 처리하지 않음</strong>
          <span className="sheet-skip-note">
            {off
              ? '이 시트는 읽지도 검사하지도 않고, 결과 파일에 원본 그대로 들어갑니다.'
              : '체크하면 이 시트는 건너뜁니다. 학습용·참고용 시트처럼 가릴 필요가 없을 때 쓰세요.'}
          </span>
        </span>
      </label>
      <div className="column-cards" role="group" aria-label="마스킹할 열" hidden={off}>
        <label className="column-card column-card-all">
          <input
            ref={allRef}
            type="checkbox"
            disabled={disabled}
            checked={!!group?.columns.length && chosen === group.columns.length}
            onChange={(e) => selectAll(e.target.checked)}
          />
          <span className="column-card-name">전체 선택</span>
        </label>
        {group?.columns.map((c) => {
          const p = policy(group, c),
            selected = !isOff(p.mode)
          return (
            <label
              className={'column-card' + (selected ? ' selected' : '')}
              key={c.col_key}
            >
              <input
                type="checkbox"
                disabled={disabled}
                checked={selected}
                onChange={(e) => toggle(c, e.target.checked)}
              />
              <span className="column-card-name">{columnName(c)}</span>
              <span className="column-card-note">
                {!selected
                  ? '그대로 두기'
                  : p.mode === 'full'
                    ? '열 전체 가리기'
                    : '내용 속 개인정보 가리기'}
              </span>
            </label>
          )
        })}
      </div>
      <details className="profile" hidden={off}>
        <summary>고급 설정</summary>
        <div className="policy-row">
          <label htmlFor="mask-style">마스킹 표시</label>
          <select
            id="mask-style"
            disabled={disabled}
            value={maskStyle}
            onChange={(e) => setMaskStyle(e.target.value)}
          >
            <option value="token">유형 이름 표시 · [전화번호]</option>
            <option value="block">내용만 가림 · ████████</option>
          </select>
        </div>
        {group?.columns.map((c) => (
          <div className="policy-row" key={c.col_key}>
            <label htmlFor={`mode-${c.col_key}`}>{columnName(c)}</label>
            <select
              id={`mode-${c.col_key}`}
              disabled={disabled}
              value={policy(group, c).mode}
              onChange={(e) => change(group, c, { mode: e.target.value })}
            >
              {Object.entries(MODES).map(([v, label]) => (
                <option
                  key={v}
                  value={v}
                  disabled={c.required_full && v === 'partial'}
                >
                  {label}
                </option>
              ))}
            </select>
            {policy(group, c).mode === 'full' && (
              <select
                aria-label={`${columnName(c)} 개인정보 유형`}
                disabled={disabled || !types.length}
                value={policy(group, c).pii_type}
                onChange={(e) => change(group, c, { pii_type: e.target.value })}
              >
                {types.map((t) => (
                  <option key={t.code} value={t.code}>
                    {t.label}
                  </option>
                ))}
              </select>
            )}
          </div>
        ))}
      </details>
      {locked && (
        <div className="banner" role="status">
          처리 중에는 열 선택을 변경할 수 없습니다.
        </div>
      )}
      {offCount > 0 && (
        <p className="sheet-skip-summary">
          처리하지 않는 시트 {offCount}개는 원본 그대로 결과 파일에 들어갑니다.
        </p>
      )}
      {!count && (
        <p className="warning" id="selection-reason">
          {offCount === groups.length
            ? '모든 시트를 처리하지 않음으로 두었습니다. 처리할 시트를 하나 이상 남겨 주세요.'
            : '마스킹할 열을 하나 이상 선택해야 시작할 수 있습니다.'}
        </p>
      )}
      {reprocess && (
        <div className="banner warn" role="alert">
          <strong>다시 마스킹하면 새 결과를 만듭니다.</strong>
          <p>지금까지 수정한 내용은 새 결과에 이어지지 않습니다.</p>
          <div className="actions">
            <button onClick={() => setReprocess(false)}>돌아가기</button>
            <button
              className="primary"
              disabled={disabled || !count}
              onClick={() => {
                setReprocess(false)
                onStart()
              }}
            >
              다시 마스킹
            </button>
          </div>
        </div>
      )}
      <div className="column-action-bar">
        <span className="spacer" />
        <button
          className="primary"
          aria-describedby={!count ? 'selection-reason' : undefined}
          disabled={disabled || !count || plan.files.some((f) => !f.ok)}
          onClick={() => (existingJob ? setReprocess(true) : onStart())}
        >
          마스킹 시작 →
        </button>
      </div>
    </section>
  )
}
