import test from 'node:test'
import assert from 'node:assert/strict'
import { columnName, selectionLabel } from '../src/columnLabels.js'
import { supportsWorkflow, assertWorkflowSupport } from '../src/api.js'

test('실제 영문 열 이름에 한글 설명을 표시하고 모르는 이름은 유지한다', () => {
  assert.equal(columnName({ header_guess: 'APLCNT_NM' }), '신청인명')
  assert.equal(columnName({ header_guess: 'CVPL_NO' }), '민원 접수번호')
  assert.equal(columnName({ header_guess: 'QSTN_CN' }), '민원 내용')
  assert.equal(columnName({ header_guess: '사내 항목' }), '사내 항목')
})
test('추천 정보가 없는 구버전 응답을 직접 선택으로 표시하지 않는다', () => {
  assert.equal(selectionLabel({ verdict: 'skip' }, { mode: 'keep', pii_type: 'name' }), '추천 정보 확인 필요')
  const recommended = { recommended: true, recommended_mode: 'full', pii_type: 'name' }
  assert.equal(selectionLabel(recommended, { mode: 'full', pii_type: 'name' }), '마스킹 추천')
  assert.equal(selectionLabel(recommended, { mode: 'keep', pii_type: 'name' }), '사용자가 변경함')
})
test('화면의 안전 기능을 지원하는 서버에서만 처리를 시작한다', () => {
  assert.equal(supportsWorkflow({ ok: true, version: '0.8.0' }), false)
  assert.throws(() => assertWorkflowSupport({ ok: true }), /서버의 버전이 다릅니다/)
  assert.equal(supportsWorkflow({ workflow_api_version: 1, capabilities: { column_actions: true, review_confirmation: true, download_validation: true } }), true)
  const legacy = { workflow_api_version:1, capabilities:{column_actions:true,review_confirmation:true,download_validation:true} }
  assert.throws(() => assertWorkflowSupport(legacy), /파일·시트별 열 선택/)
  assert.doesNotThrow(() => assertWorkflowSupport({ ...legacy,capabilities:{...legacy.capabilities,column_action_scopes:true} }))
})
