import test from 'node:test'
import assert from 'node:assert/strict'
import { resultState, processingPhase, formatDuration, formatEta } from '../src/jobPresentation.js'

const done = { status: 'done', files: [{ status: 'done', out: 'result.xlsx' }] }
test('처리 완료만으로 검증 성공이나 다운로드를 허용하지 않는다', () => {
  assert.equal(resultState(done, null).canDownload, false)
  assert.equal(resultState(done, { must_review: 0 }).canDownload, false)
})
test('실패·중단·미생성 결과·미반영 수정·조회 오류는 다운로드를 제한한다', () => {
  for (const status of ['failed', 'cancelled', 'running', 'queued']) {
    assert.equal(resultState({ ...done, status }, { must_review: 0 }).canDownload, false)
  }
  assert.equal(resultState(done, { must_review: 1 }).canDownload, false)
  for (const options of [{ dirty: true }, { loading: true }, { error: '서버 오류' }]) {
    assert.equal(resultState(done, { must_review: 0 }, options).canDownload, false)
  }
  assert.equal(resultState({ ...done, files: [] }, { must_review: 0 }).canDownload, false)
})
test('기존 다운로드는 완료 산출물·파일 검증 상태가 확인된 경우 제공한다', () => {
  assert.equal(resultState(done, { workflow: { can_download: true } }).canDownload, true)
  assert.equal(resultState(done, { workflow: { remaining: 2 } }).needsReview, true)
})

test('미검토·위험 경고는 파일 준비 완료 상태의 다운로드를 막거나 검토 완료로 표시하지 않는다', () => {
  const result = resultState(done, { workflow: { can_download: true, remaining:196, blocked:12, confirmed:0 } })
  assert.equal(result.canDownload, true)
  assert.equal(result.needsReview, true)
  assert.equal(result.label, '마스킹 결과 파일이 준비되었습니다')
  assert.ok(!result.label.includes('검토 완료'))
})
test('진행률 100%여도 서버 완료 전에는 파일 생성 단계로 유지한다', () => {
  assert.equal(processingPhase({ status: 'running', total_cells: 20, percent: 100, message: '마스킹된 엑셀을 만드는 중' }), 'writing')
  assert.equal(processingPhase({ status: 'queued' }), 'queued')
  assert.equal(processingPhase({ status: 'running', total_cells: 20 }), 'masking')
  assert.equal(processingPhase({ status: 'running', total_cells: 0 }), 'reading')
  assert.equal(formatDuration(undefined), '확인 중')
})
test('ETA는 남은 시간 약 n분, 계산 전(null)은 계산 중으로 표시한다', () => {
  assert.equal(formatEta(null), '남은 시간 계산 중')
  assert.equal(formatEta(undefined), '남은 시간 계산 중')
  assert.equal(formatEta(0), '남은 시간 약 1분')
  assert.equal(formatEta(59.9), '남은 시간 약 1분')
  assert.equal(formatEta(60), '남은 시간 약 1분')
  assert.equal(formatEta(61), '남은 시간 약 2분')
  assert.equal(formatEta(600), '남은 시간 약 10분')
})
