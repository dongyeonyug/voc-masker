// Production bundle + real HTTP API. DOM assertions do not replace visual browser validation.
import { JSDOM, VirtualConsole } from 'jsdom'
import { readFile, writeFile } from 'node:fs/promises'
import assert from 'node:assert/strict'
const [base, fixture, report] = process.argv.slice(2)
const html = await (await fetch(base)).text(),
  script = html.match(/<script[^>]+src="([^"]+)"/)[1]
const code = await (await fetch(new URL(script, base))).text()
const errors = [],
  passed = []
const logs = new VirtualConsole()
logs.on('jsdomError', (e) => errors.push(String(e)))
logs.on('error', (...e) => errors.push(e.join(' ')))
let download,
  failSave = false,
  failAfterCommit = false,
  failDownload = false
const dom = new JSDOM(html, {
    url: base,
    runScripts: 'outside-only',
    pretendToBeVisual: true,
    virtualConsole: logs,
  }),
  w = dom.window,
  d = w.document
w.FormData = FormData
w.fetch = async (url, options) => {
  if (failSave && String(url).endsWith('/review/grid/edit')) {
    failSave = false
    return new Response(JSON.stringify({ detail: '합성 저장 오류' }), {
      status: 503,
      headers: { 'content-type': 'application/json' },
    })
  }
  if (failDownload && /download\/file/.test(url)) {
    failDownload = false
    return new Response(JSON.stringify({ detail: '합성 다운로드 오류' }), {
      status: 503,
      headers: { 'content-type': 'application/json' },
    })
  }
  if (failAfterCommit && String(url).endsWith('/review/grid/edit')) {
    failAfterCommit = false
    const committed = await fetch(new URL(url, base), options)
    assert.equal(committed.status, 200)
    return new Response(JSON.stringify({ detail: '저장 후 연결 끊김' }), {
      status: 503,
      headers: { 'content-type': 'application/json' },
    })
  }
  return fetch(new URL(url, base), options)
}
w.URL.createObjectURL = (blob) => {
  download = blob
  return 'blob:synthetic'
}
w.URL.revokeObjectURL = () => {}
w.HTMLAnchorElement.prototype.click = function () {}
w.eval(code)
const wait = async (fn, label) => {
  const until = Date.now() + 30000
  while (Date.now() < until) {
    if (fn()) return
    await new Promise((r) => setTimeout(r, 15))
  }
  throw Error(`Timeout ${label}\n${d.body.textContent.slice(-2500)}`)
}
const visible = (el) => !el.closest('[hidden]')
const button = (label) =>
  [...d.querySelectorAll('button')].find(
    (b) => visible(b) && b.textContent.trim() === label,
  )
const click = async (label) => {
  await wait(() => button(label) && !button(label).disabled, label)
  button(label).click()
  await new Promise((r) => setTimeout(r, 10))
}
const change = (el, value) => {
  const proto =
    el.tagName === 'SELECT'
      ? w.HTMLSelectElement.prototype
      : w.HTMLInputElement.prototype
  Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, value)
  el.dispatchEvent(
    new w.Event(el.tagName === 'SELECT' ? 'change' : 'input', {
      bubbles: true,
    }),
  )
}
const cell = (address) => d.querySelector(`[data-address="${address}"]`)
const open = async (address) => {
  await wait(() => cell(address), address)
  cell(address).closest('tr').querySelector('.row-review button').click()
  await wait(() => d.querySelector('[role=dialog]'), 'dialog')
  change(d.querySelector('[aria-label="수정할 셀"]'), address)
  await wait(
    () => d.querySelector('#cell-editor-title').textContent.includes(address),
    'active address',
  )
}
const saveClose = async () => {
  await click('저장 후 닫기')
  await wait(() => !d.querySelector('[role=dialog]'), 'saved and closed')
}
try {
  await wait(() => d.querySelector('input[type=file]'), 'upload')
  const f = new File([await readFile(fixture)], 'synthetic.xlsx', {
    type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
  })
  Object.defineProperty(d.querySelector('input[type=file]'), 'files', {
    configurable: true,
    value: [f],
  })
  d.querySelector('input[type=file]').dispatchEvent(
    new w.Event('change', { bubbles: true }),
  )
  await click('열 선택으로 →')
  await wait(() => d.querySelectorAll('.column-option').length === 4, 'columns')
  const labels = [...d.querySelectorAll('.column-table label')]
  assert.deepEqual(
    labels.map((x) => x.textContent),
    ['등록일', '민원 내용', '처리 상태', '전화번호'],
  )
  const content = labels.find((x) => x.textContent === '민원 내용'),
    checkbox = d.getElementById(content.htmlFor)
  content.click()
  await wait(() => !checkbox.checked, 'label single toggle')
  content.click()
  await wait(() => checkbox.checked, 'label restore')
  content.closest('tr').querySelector('td:last-child').click()
  await wait(() => !checkbox.checked, 'row single toggle')
  checkbox.click()
  await wait(() => checkbox.checked, 'checkbox single toggle')
  assert.equal(
    d.querySelector('[aria-label="현재 양식 전체 열 선택"]').indeterminate,
    true,
  )
  await click('전체 해제')
  // Emptying only one worksheet must not disable processing selected columns in another.
  assert.equal(button('선택한 열 마스킹 시작 →').disabled, false)
  const groups = d.querySelector('[aria-label="파일·시트 양식"]')
  change(groups, groups.options[1].value)
  await new Promise((r) => setTimeout(r, 20))
  await click('전체 해제')
  assert.equal(button('선택한 열 마스킹 시작 →').disabled, true)
  assert.ok(d.querySelector('#selection-reason'))
  await click('전체 선택')
  for (const name of ['등록일', '처리 상태'])
    [...d.querySelectorAll('.column-table label')]
      .find((x) => x.textContent === name)
      .click()
  await new Promise((r) => setTimeout(r, 20))
  change(groups, groups.options[0].value)
  await new Promise((r) => setTimeout(r, 20))
  await click('전체 선택')
  await wait(
    () =>
      [...d.querySelectorAll('.column-option input')].every((x) => x.checked),
    'select all',
  )
  labels.find((x) => x.textContent === '등록일').click()
  labels.find((x) => x.textContent === '처리 상태').click()
  await click('← 파일 업로드')
  await click('열 선택으로 →')
  assert.equal(d.getElementById(content.htmlFor).checked, true)
  assert.equal(d.querySelectorAll('.column-option.selected').length, 2)
  passed.push(
    'row/checkbox/select-all/mixed selection and back navigation persistence',
  )
  await click('선택한 열 마스킹 시작 →')
  await wait(() => cell('B2') && !d.querySelector('.view-processing'), 'review')
  assert.equal(cell('A2'), null)
  assert.equal(cell('C2'), null)
  assert.equal(d.querySelectorAll('.spreadsheet tbody tr').length, 3)
  cell('B2').click()
  await new Promise((r) => setTimeout(r, 20))
  assert.equal(d.querySelector('[role=dialog]'), null)
  assert.ok(!cell('B2').querySelector('mark'))
  assert.ok(cell('D2').querySelector('mark'))
  passed.push(
    'zero-detection selected column/rows remain visible; reading does not edit',
  )
  const search = d.querySelector('input[type=search]')
  change(search, 'B2')
  await wait(
    () => d.querySelectorAll('.spreadsheet tbody tr').length === 1,
    'search',
  )
  await click('← 열 선택으로')
  w.history.back()
  await wait(() => d.querySelector('.view-review'), 'browser back')
  assert.equal(search.value, 'B2')
  w.history.forward()
  await wait(() => d.querySelector('.view-columns'), 'browser forward')
  await click('기존 결과로 돌아가기')
  assert.equal(search.value, 'B2')
  await click('필터 모두 해제')
  const handle = d.querySelector('.column-resizer')
  handle.dispatchEvent(
    new w.KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }),
  )
  await new Promise((r) => setTimeout(r, 10))
  assert.equal(Number(handle.getAttribute('aria-valuenow')) >= 380, true)
  passed.push('history back/forward, filters and keyboard column resizing')
  await open('B2')
  await click('원본 비교')
  await wait(
    () => d.querySelector('.sheet-original')?.textContent.includes('홍길동'),
    'original',
  )
  const selectable = d.querySelector('.sheet-selectable'),
    node = [...selectable.childNodes].find((n) =>
      n.textContent.includes('홍길동'),
    ).firstChild,
    start = node.textContent.indexOf('홍길동'),
    range = d.createRange()
  range.setStart(node, start)
  range.setEnd(node, start + 3)
  w.getSelection().removeAllRanges()
  w.getSelection().addRange(range)
  selectable.dispatchEvent(new w.MouseEvent('mouseup', { bubbles: true }))
  await click('선택 영역 가리기')
  assert.ok(d.querySelector('.sheet-selectable mark'))
  assert.ok(!cell('B2').querySelector('mark'))
  await click('닫기')
  assert.ok(button('계속 수정'))
  await click('계속 수정')
  failSave = true
  await click('저장 후 닫기')
  await wait(
    () => d.querySelector('[role=dialog]').textContent.includes('저장 실패'),
    'save failure',
  )
  assert.ok(d.querySelector('.sheet-selectable mark'))
  await saveClose()
  await wait(() => cell('B2').textContent.includes('[이름]'), 'manual saved')
  await open('B2')
  d.querySelector('.sheet-selectable mark').click()
  change(d.querySelector('[aria-label="개인정보 유형"]'), 'email')
  await click('선택한 유형으로 변경')
  failAfterCommit = true
  await click('저장 후 닫기')
  await wait(
    () => d.querySelector('[role=dialog]').textContent.includes('저장 실패'),
    'lost save response',
  )
  await click('변경 버리고 서버 값 다시 읽기')
  await wait(
    () => d.querySelector('.sheet-selectable').textContent.includes('[이메일]'),
    'restore committed server state',
  )
  await click('닫기')
  await wait(() => !d.querySelector('[role=dialog]'), 'close recovered save')
  await wait(() => cell('B2').textContent.includes('[이메일]'), 'retype')
  await open('B2')
  d.querySelector('.sheet-selectable mark').click()
  await click('개인정보 아님 · 해제')
  await saveClose()
  await wait(() => cell('B2').textContent.includes('홍길동'), 'release')
  await open('B2')
  await click('이메일 마스킹 복원')
  await saveClose()
  await wait(() => cell('B2').textContent.includes('[이메일]'), 'restore')
  await open('B2')
  await click('수정 되돌리기')
  await saveClose()
  await wait(() => cell('B2').textContent.includes('홍길동'), 'undo')
  await open('B2')
  await click('이메일 마스킹 복원')
  await saveClose()
  await wait(
    () => cell('B2').textContent.includes('[이메일]'),
    'restore undone',
  )
  passed.push(
    'Unicode selection, metadata highlights, staged edit, discard guard, original comparison, save failure/retry, retype/release/restore/undo',
  )
  await click('보조')
  await wait(() => cell('B2')?.textContent.includes('보조 시트'), 'other sheet')
  await click('접수')
  await wait(() => cell('B2')?.textContent.includes('[이메일]'), 'return sheet')
  await click('전체 열 보기')
  await wait(() => cell('A2'), 'all columns')
  assert.equal(d.querySelectorAll('.spreadsheet tbody tr').length, 3)
  passed.push('worksheet isolation and all-columns display')
  for (let attempt = 0; attempt < 30; attempt++) {
    await click('다운로드로 이동 →')
    await wait(
      () =>
        d.querySelector('.view-download') ||
        d.querySelector('.sheet-issues button'),
      'validation result',
    )
    if (d.querySelector('.view-download')) break
    const issue = [...d.querySelectorAll('.sheet-issues button')].find(
      (b) => !b.disabled,
    )
    assert.ok(issue, 'actionable issue')
    issue.click()
    await click('검토 확인')
    await saveClose()
  }
  await wait(
    () =>
      d.querySelector('.view-download') &&
      button('Excel 다운로드 ↓') &&
      !button('Excel 다운로드 ↓').disabled,
    'download screen',
  )
  failDownload = true
  await click('Excel 다운로드 ↓')
  await wait(
    () => d.body.textContent.includes('합성 다운로드 오류'),
    'download failure',
  )
  assert.ok(d.querySelector('.view-download'))
  await click('Excel 다운로드 ↓')
  await wait(() => download, 'download bytes')
  await writeFile(
    report + '/dom-result.xlsx',
    Buffer.from(await download.arrayBuffer()),
  )
  passed.push(
    'whole-workbook required review, regenerated validated output, recoverable download failure, actual XLSX download',
  )
  await click('← 결과 검토로 돌아가기')
  await wait(() => d.querySelector('.view-review'), 'return review')
  assert.ok(cell('B2'))
  assert.deepEqual(errors, [])
  await writeFile(
    report + '/dom-verification.json',
    JSON.stringify(
      {
        surface:
          'jsdom + production bundle + isolated real server; NOT a visual browser test',
        passed,
        errors,
      },
      null,
      2,
    ),
  )
  console.log('PASS ' + passed.join('\nPASS '))
} finally {
  dom.window.close()
}

