// 합성 데이터와 실제 로컬 FastAPI 서버로 기존 api.js 계약을 확인한다.
import assert from 'node:assert/strict'
import { readFile, writeFile } from 'node:fs/promises'
import { api } from '../src/api.js'
import { resultState } from '../src/jobPresentation.js'

const [base, root] = process.argv.slice(2)
const nativeFetch = globalThis.fetch
globalThis.fetch = (url, options) => nativeFetch(new URL(url, base), options)
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
async function waitJob(id, predicate = (j) => ['done', 'failed', 'cancelled'].includes(j.status)) {
  const deadline = Date.now() + 20000
  while (Date.now() < deadline) {
    const job = await api.job(id)
    if (predicate(job)) return job
    await sleep(20)
  }
  throw new Error('작업 대기 시간 초과')
}
const bytes = await readFile(`${root}/sample.xlsx`)
const files = ['sample-a.xlsx', 'sample-b.xlsm'].map((name) => new File([bytes], name))
assert.equal((await api.health()).ok, true)
assert.ok((await api.engines()).engines.length)
const plan = await api.createPlan(files)
assert.equal(plan.files.filter((f) => f.ok).length, 2)
assert.equal(plan.groups.length, 1)
const overrides = [{ group: plan.groups[0].gid, col_key: 'B', verdict: 'skip' }, { group: plan.groups[0].gid, col_key: 'C', verdict: 'freetext' }]
const columnActions = [{ group: plan.groups[0].gid, col_key: 'B', mode: 'keep' }, { group: plan.groups[0].gid, col_key: 'C', mode: 'partial' }]
let { job } = await api.startJob({ planId: plan.plan_id, columnActions, engine: 'regex-dummy', maskStyle: 'token' })
job = await waitJob(job.id)
assert.equal(job.status, 'done')
const columns = await api.columns(job.id)
assert.equal(job.column_actions.filter((c) => c.col_key === 'B' && c.mode === 'keep').length, 2)
assert.equal(job.column_actions.filter((c) => c.col_key === 'C' && c.mode === 'partial').length, 2)
console.log('PASS 다중 XLSX/XLSM 업로드·양식 묶음·열 변경 실제 반영')

const sse = await fetch(api.eventsUrl(job.id))
assert.match(sse.headers.get('content-type'), /text\/event-stream/)
const frames = await sse.text()
assert.match(frames, /event: end/)
assert.ok(frames.includes(job.id))
console.log('PASS 실제 SSE 최종 상태·종료 이벤트')

const summary = await api.reviewSummary(job.id)
assert.equal(resultState(job, summary).canDownload, false)
for (const url of [api.dlFile(job.id, 0), api.dlCombined(job.id), api.dlZip(job.id)]) assert.equal((await fetch(url)).status, 403)
async function confirmAll(id) {
  const all = await api.reviewRows(id, { limit: 200 })
  for (const row of all.items) for (const cell of row.cells) {
    const d = await api.reviewDetail(id, cell.id, 'all', row.file_idx)
    if (d.review_required && !d.blocked) await api.confirmReview(id, cell.id, d.revision)
  }
}
console.log('PASS 검토 전 개별·통합·ZIP 직접 다운로드 모두 403 차단')
const sheet = summary.layout[0].sheets[0].sheet
const rows = await api.reviewRows(job.id, { file: 0, sheet, columns: ['C'] })
const cellId = rows.items[0].cells[0].id
const detail = await api.reviewDetail(job.id, cellId, 'all', 0)
const start = detail.original.indexOf('합성')
assert.ok(start >= 0)
const types = await api.piiTypes()
assert.ok(types.types.some((t) => t.code === 'name'))
await api.addSpan(job.id, cellId, start, start + 2, 'name')
let changed = await api.reviewDetail(job.id, cellId, 'all', 0)
const added = changed.spans.find((s) => s.origin === 'user')
assert.ok(added)
await api.retypeSpan(job.id, added.id, 'phone')
await api.releaseSpan(job.id, added.id)
assert.equal((await api.reviewDetail(job.id, cellId, 'all', 0)).spans.find((s) => s.id === added.id).state, 'released')
await api.restoreSpan(job.id, added.id)
const rebuilt = await api.rebuild(job.id)
assert.equal(rebuilt.ok, true)
assert.match((await api.reviewDetail(job.id, cellId, 'all', 0)).masked, /\[전화번호\]/)
await confirmAll(job.id)
assert.equal((await api.validate(job.id)).can_download, true)
for (const [name, url] of [['result.xlsx', api.dlFile(job.id, 0)], ['combined.xlsx', api.dlCombined(job.id)], ['results.zip', api.dlZip(job.id)]]) {
  const response = await fetch(url)
  assert.equal(response.status, 200)
  const output = Buffer.from(await response.arrayBuffer())
  assert.equal(output.subarray(0, 2).toString(), 'PK')
  await writeFile(`${root}/${name}`, output)
}
console.log('PASS 검수 추가·유형 변경·해제·복원·재생성·개별/통합 Excel·ZIP 다운로드')
await api.releaseSpan(job.id, added.id)
assert.equal((await api.job(job.id)).workflow.can_download, false)
for (const url of [api.dlFile(job.id, 0), api.dlCombined(job.id), api.dlZip(job.id)]) assert.equal((await fetch(url)).status, 403)
await assert.rejects(api.confirmReview(job.id, cellId, 0))
await api.restoreSpan(job.id, added.id)
await api.rebuild(job.id)
await confirmAll(job.id)
assert.equal((await api.validate(job.id)).can_download, true)
console.log('PASS 수정 후 검증·검토 무효화 및 최신 버전 재승인')

const warnedPlan = await api.createPlan([new File([await readFile(`${root}/warning.xlsx`)], 'warning.xlsx')])
const warned = await api.startJob({ planId: warnedPlan.plan_id, engine: 'regex-dummy', columnActions: [] })
const warningJob = await waitJob(warned.job.id)
const warningSummary = await api.reviewSummary(warningJob.id)
assert.ok(warningSummary.must_review > 0)
assert.equal(resultState(warningJob, warningSummary).canDownload, false)
console.log('PASS 실제 검토 요망 응답에 따른 화면 다운로드 제한')

await assert.rejects(api.createPlan([new File(['invalid'], 'invalid.txt')]))
const badPlan = await api.createPlan([new File(['not an Excel zip'], 'broken.xlsx')])
assert.equal(badPlan.files[0].ok, false)
const failed = await api.startJob({ planId: badPlan.plan_id, engine: 'regex-dummy' })
const failedJob = await waitJob(failed.job.id)
assert.equal(failedJob.status, 'failed')
assert.equal(resultState(failedJob, { must_review: 0 }).canDownload, false)
console.log('PASS 지원하지 않는 형식·손상 Excel·실패 상태 및 다운로드 제한')
const engineFailed = await api.startJob({ planId: plan.plan_id, columnActions, engine: 'failed-fixture' })
const engineFailure = await waitJob(engineFailed.job.id)
assert.equal(engineFailure.status, 'failed')
assert.match(engineFailure.error, /탐지 엔진 실행에 실패/)
for (const url of [api.dlFile(engineFailure.id, 0), api.dlCombined(engineFailure.id), api.dlZip(engineFailure.id)]) assert.equal((await fetch(url)).status, 403)
console.log('PASS 실제 탐지 엔진 실패와 탐지 없음 구분·직접 다운로드 차단')

const slow = await api.startJob({ planId: plan.plan_id, engine: 'slow-fixture', overrides })
const liveResponse = await fetch(api.eventsUrl(slow.job.id))
const liveFrames = liveResponse.text()
await waitJob(slow.job.id, (j) => j.done_cells > 0 && j.done_cells < j.total_cells)
await api.cancel(slow.job.id)
const paused = await waitJob(slow.job.id)
assert.equal(paused.status, 'cancelled')
assert.equal(paused.resumable, true)
const received = await liveFrames
assert.match(received, /"status": "running"/)
assert.match(received, /"status": "cancelled"/)
await api.resume(paused.id)
const resumed = await waitJob(paused.id)
assert.equal(resumed.status, 'done')
assert.equal(resumed.resumed, 1)
assert.equal(resumed.done_cells, resumed.total_cells)
console.log('PASS 실제 중단·재개 API (테스트용 지연 정규식 엔진)')
assert.ok((await api.retained()).items.some((i) => i.job_id === job.id))
