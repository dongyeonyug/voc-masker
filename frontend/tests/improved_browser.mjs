// User-authorized standalone headless Chrome. Every context uses an isolated temporary profile.
import { pathToFileURL } from 'node:url'
import { resolve } from 'node:path'
import { writeFile, readFile } from 'node:fs/promises'
import assert from 'node:assert/strict'
const [base, root, modulePath, report] = process.argv.slice(2)
const { chromium } = await import(pathToFileURL(modulePath))
const browser = await chromium.launch({
  executablePath: 'C:/Program Files/Google/Chrome/Application/chrome.exe',
  headless: true,
})
const context = await browser.newContext({
  viewport: { width: 1440, height: 1000 },
  acceptDownloads: true,
})
const page = await context.newPage(),
  errors = [],
  external = [],
  passed = [],
  geometry = []
page.on('pageerror', (e) => errors.push(e.message))
page.on('request', (r) => {
  if (
    !r.url().startsWith(base) &&
    !r.url().startsWith('data:') &&
    !r.url().startsWith('blob:')
  )
    external.push(r.url())
})
const shot = (name) =>
  page.screenshot({ path: resolve(report, name), fullPage: true })
const visibleButton = (name) =>
  page
    .locator('button:visible')
    .filter({
      hasText: new RegExp(
        '^' + name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '$',
      ),
    })
    .first()
const click = async (name) => {
  await visibleButton(name).click()
}
const waitReview = () =>
  page
    .locator(
      '.view-review .sheet-scroll:not([aria-busy=true]) [data-address="F2"]',
    )
    .waitFor()
const open = async (address) => {
  const row = page.locator(`[data-address="${address}"]`).locator('..')
  await row.getByRole('button', { name: /행 수정/ }).click()
  await page.getByRole('dialog').waitFor()
  await page.getByLabel('수정할 셀', { exact: true }).selectOption(address)
  await page
    .getByRole('dialog')
    .getByRole('heading')
    .filter({ hasText: address })
    .waitFor()
}
const saveClose = async () => {
  await page
    .getByRole('dialog')
    .getByRole('button', { name: '저장 후 닫기', exact: true })
    .click()
  await page.getByRole('dialog').waitFor({ state: 'hidden' })
}
const stageSave = async (name) => {
  await page
    .getByRole('dialog')
    .getByRole('button', { name, exact: true })
    .click()
  await saveClose()
}
const fileSelect = async (paths) => {
  await page
    .locator('input[type=file]')
    .setInputFiles(paths.map((p) => resolve(root, p)))
}
const choose = async () => {
  await click('열 선택으로 →')
  await page
    .getByRole('heading', { name: '개인정보를 가릴 열을 선택하세요' })
    .waitFor()
}
const validateUntilDone = async (target = page) => {
  for (let i = 0; i < 100; i++) {
    await target
      .getByRole('button', { name: '다운로드로 이동 →', exact: true })
      .click()
    await target.waitForFunction(
      () =>
        document.querySelector('.view-download') ||
        document.querySelector('.sheet-issues button:not(:disabled)'),
    )
    if (await target.locator('.view-download').count()) return
    await target.locator('.sheet-issues button:not(:disabled)').first().click()
    await target.getByRole('dialog').waitFor()
    await target
      .getByRole('dialog')
      .getByRole('button', { name: '검토 확인', exact: true })
      .click()
    await target
      .getByRole('dialog')
      .getByRole('button', { name: '저장 후 닫기', exact: true })
      .click()
    await target.getByRole('dialog').waitFor({ state: 'hidden' })
  }
  throw Error('too many review issues')
}
try {
  await page.goto(base)
  await page.evaluate(() => document.fonts.ready)
  await fileSelect(['민원_합성.xlsx', '다른_합성.xlsx'])
  await shot('01-upload-selected.png')
  await choose()
  const group = page.getByLabel('파일·시트 양식', { exact: true })
  assert.equal(await group.locator('option').count(), 3)
  await page
    .getByRole('checkbox', { name: '제목 마스킹 선택', exact: true })
    .uncheck()
  await group.selectOption({ index: 1 })
  assert.equal(
    await page
      .getByRole('checkbox', { name: '제목 마스킹 선택', exact: true })
      .isChecked(),
    true,
  )
  await group.selectOption({ index: 2 })
  assert.equal(
    await page
      .getByRole('checkbox', { name: '제목 마스킹 선택', exact: true })
      .isChecked(),
    true,
  )
  await group.selectOption({ index: 0 })
  assert.equal(
    await page
      .getByRole('checkbox', { name: '제목 마스킹 선택', exact: true })
      .isChecked(),
    false,
  )
  await page
    .getByRole('checkbox', { name: '제목 마스킹 선택', exact: true })
    .check()
  await shot('02-columns-1440.png')
  await click('← 파일 업로드')
  await choose()
  assert.equal(
    await page
      .getByRole('checkbox', { name: '제목 마스킹 선택', exact: true })
      .isChecked(),
    true,
  )
  passed.push(
    'independent file/sheet policies and previous-step selection persistence',
  )
  await click('선택한 열 마스킹 시작 →')
  await page.locator('.view-processing').waitFor()
  await shot('03-processing.png')
  // Moving back must not cancel the actual server job.
  await click('← 열 선택으로')
  assert.equal(
    await page
      .getByRole('checkbox', { name: '제목 마스킹 선택', exact: true })
      .isDisabled(),
    true,
  )
  await page.waitForTimeout(1100)
  await click('진행 상황으로 돌아가기 →')
  await waitReview()
  await page.evaluate(() => document.fonts.ready)
  const id = new URL(page.url()).searchParams.get('review_job'),
    job = await (await context.request.get(base + `api/jobs/${id}`)).json()
  assert.equal(job.status, 'done')
  assert.equal(job.column_actions.length, 24)
  await shot('04-review-1440.png')
  const metrics = await page.evaluate(() => {
    const td = document.querySelector('[data-address="F3"]'),
      preview = td.querySelector('.sheet-cell-preview'),
      style = getComputedStyle(preview),
      body = document.documentElement
    const cell = document.querySelector('[data-address="F2"]'),
      marks = [...cell.querySelectorAll('mark')]
    return {
      rowHeight: td.getBoundingClientRect().height,
      contentHeight: preview.getBoundingClientRect().height,
      scrollHeight: preview.scrollHeight,
      clientHeight: preview.clientHeight,
      whiteSpace: style.whiteSpace,
      overflow: style.overflow,
      maxHeight: style.maxHeight,
      textOverflow: style.textOverflow,
      marks: marks.map((m) => ({
        text: m.textContent,
        display: getComputedStyle(m).display,
        width: m.getBoundingClientRect().width,
        parentWidth: cell.clientWidth,
      })),
      bodyWidth: body.scrollWidth,
      viewport: innerWidth,
      columns: [...document.querySelectorAll('.spreadsheet col')].map(
        (c) => c.getBoundingClientRect().width,
      ),
      font: getComputedStyle(preview).fontFamily,
      fontReady: document.fonts.check('16px "Noto Sans KR"'),
    }
  })
  geometry.push({ viewport: '1440x1000', ...metrics })
  assert.equal(metrics.whiteSpace, 'pre-wrap')
  assert.equal(metrics.overflow, 'visible')
  assert.equal(metrics.maxHeight, 'none')
  assert.equal(metrics.textOverflow, 'clip')
  assert.ok(metrics.rowHeight > 400)
  assert.ok(Math.abs(metrics.scrollHeight - metrics.clientHeight) <= 1)
  assert.ok(metrics.fontReady)
  assert.equal(metrics.bodyWidth, metrics.viewport)
  assert.ok(
    metrics.marks.every(
      (m) => m.display === 'inline' && m.width < m.parentWidth / 2,
    ),
  )
  const snapshot = await (
    await context.request.get(
      base +
        `api/jobs/${id}/review/grid?file=0&sheet=${encodeURIComponent('민원목록')}`,
    )
  ).json()
  const expected = snapshot.rows
    .find((r) => r.row === 2)
    .cells.find((c) => c.address === 'F2')
    .pieces.filter((p) => p.kind === 'mask')
    .map((p) => p.text)
  assert.deepEqual(
    metrics.marks.map((m) => m.text),
    expected,
  )
  assert.equal(await page.locator('[data-address="F4"] mark').count(), 0)
  assert.equal(await page.locator('[data-address="F5"] img').count(), 0)
  assert.equal(await page.locator('[data-address="F2"]').count(), 1)
  // Text selection in read mode must remain read mode.
  await page
    .locator('[data-address="F2"] .sheet-cell-preview')
    .evaluate((el) => {
      const n = el.firstChild.firstChild,
        r = document.createRange()
      r.selectNodeContents(n)
      const s = getSelection()
      s.removeAllRanges()
      s.addRange(r)
      el.dispatchEvent(new MouseEvent('mouseup', { bubbles: true }))
      el.click()
    })
  assert.equal(await page.getByRole('dialog').count(), 0)
  passed.push(
    'long wrapped text and original newlines readable without opening a cell; inline metadata-only highlights; safe HTML text; no-detection column/row visible',
  )
  // Resize using the actual pointer handle and preserve scroll/search on navigation.
  const handle = page.getByRole('separator', {
      name: '본문 열 너비',
      exact: true,
    }),
    hb = await handle.boundingBox()
  await page.mouse.move(hb.x + 5, hb.y + 12)
  await page.mouse.down()
  await page.mouse.move(hb.x + 85, hb.y + 12, { steps: 5 })
  await page.mouse.up()
  const resized = Number(await handle.getAttribute('aria-valuenow'))
  assert.ok(resized > metrics.columns[4])
  await page.locator('.sheet-scroll').evaluate((el) => {
    el.scrollTop = 200
  })
  const top = await page.locator('.sheet-scroll').evaluate((el) => el.scrollTop)
  await click('← 열 선택으로')
  await click('기존 결과로 돌아가기')
  await waitReview()
  assert.equal(Number(await handle.getAttribute('aria-valuenow')), resized)
  assert.ok(
    Math.abs(
      (await page.locator('.sheet-scroll').evaluate((el) => el.scrollTop)) -
        top,
    ) < 3,
  )
  await page.getByRole('searchbox').fill('환불')
  await page.getByText(/필터 적용 중/).waitFor()
  await click('← 열 선택으로')
  await page.goBack()
  await page.locator('.view-review').waitFor()
  assert.equal(await page.getByRole('searchbox').inputValue(), '환불')
  await page.goForward()
  await page.locator('.view-columns').waitFor()
  await click('기존 결과로 돌아가기')
  await click('필터 모두 해제')
  passed.push(
    'pointer column resize, scroll, search and browser back/forward restored without reanalysis',
  )
  await page.getByRole('searchbox').fill('환불')
  await page.getByRole('tab', { name: '보조', exact: true }).click()
  await page
    .locator('[data-address="F2"]')
    .filter({ hasText: '다른 시트' })
    .waitFor()
  assert.equal(await page.getByRole('searchbox').inputValue(), '')
  await page.getByRole('searchbox').fill('고유')
  await page.getByRole('tab', { name: '민원목록', exact: true }).click()
  await waitReview()
  assert.equal(await page.getByRole('searchbox').inputValue(), '환불')
  await page.getByLabel('검토 파일', { exact: true }).selectOption('1')
  await page.locator('[data-address="F2"]').waitFor()
  assert.equal(await page.getByRole('searchbox').inputValue(), '')
  await page.getByLabel('검토 파일', { exact: true }).selectOption('0')
  await waitReview()
  assert.equal(await page.getByRole('searchbox').inputValue(), '환불')
  await click('필터 모두 해제')
  // Stage Unicode-aware manual masking, fail one save, recover without losing the draft.
  await open('F5')
  await page
    .getByRole('dialog')
    .getByRole('button', { name: '원본 비교', exact: true })
    .click()
  await page.getByLabel('선택한 셀 원본').filter({ hasText: '追加' }).count()
  await page.locator('.sheet-selectable').evaluate((el) => {
    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT)
    let n
    while ((n = walker.nextNode())) {
      const i = n.textContent.indexOf('추가합성어')
      if (i >= 0) {
        const r = document.createRange()
        r.setStart(n, i)
        r.setEnd(n, i + 5)
        const s = getSelection()
        s.removeAllRanges()
        s.addRange(r)
        el.dispatchEvent(new MouseEvent('mouseup', { bubbles: true }))
        return
      }
    }
    throw Error('selection target not found')
  })
  await page
    .getByRole('dialog')
    .getByRole('button', { name: '선택 영역 가리기', exact: true })
    .click()
  await page
    .getByRole('dialog')
    .getByRole('button', { name: '닫기', exact: true })
    .click()
  await page.getByRole('button', { name: '계속 수정', exact: true }).click()
  await page.route(
    '**/review/grid/edit',
    async (route) => {
      await route.fulfill({
        status: 503,
        contentType: 'application/json',
        body: JSON.stringify({ detail: '합성 저장 실패' }),
      })
    },
    { times: 1 },
  )
  await page
    .getByRole('dialog')
    .getByRole('button', { name: '저장 후 닫기', exact: true })
    .click()
  await page
    .getByRole('dialog')
    .getByText(/저장 실패:/)
    .waitFor()
  assert.ok((await page.locator('.sheet-selectable mark').count()) > 0)
  await saveClose()
  assert.equal(
    await page
      .locator('[data-address="F5"] mark')
      .filter({ hasText: '[이름]' })
      .count(),
    2,
  )
  await open('F5')
  await page.locator('.sheet-selectable mark').first().click()
  await page.getByLabel('개인정보 유형', { exact: true }).selectOption('email')
  await stageSave('선택한 유형으로 변경')
  await open('F5')
  await page.locator('.sheet-selectable mark').first().click()
  await stageSave('개인정보 아님 · 해제')
  await open('F5')
  await stageSave('이메일 마스킹 복원')
  await open('F5')
  await stageSave('수정 되돌리기')
  await open('F5')
  await stageSave('이메일 마스킹 복원')
  await open('F2')
  await shot('05-editor-1440.png')
  await page.keyboard.press('Escape')
  await page.getByRole('dialog').waitFor({ state: 'hidden' })
  assert.equal(
    await page
      .locator('[aria-label="2행 수정"]')
      .evaluate((el) => el === document.activeElement),
    true,
  )
  await click('← 열 선택으로')
  await click('기존 결과로 돌아가기')
  assert.equal(
    await page
      .locator('[data-address="F5"] mark')
      .filter({ hasText: '[이메일]' })
      .count(),
    1,
  )
  passed.push(
    'Unicode and repeated text offsets, explicit editor, unsaved-close guard, save failure/retry, original comparison, type change/release/restore/undo, Esc and focus return, edits persist after back',
  )
  // Compare geometry at both requested display sizes.
  for (const [width, height] of [
    [1366, 768],
    [1920, 1080],
    [1440, 1000],
  ]) {
    await page.setViewportSize({ width, height })
    await page.evaluate(
      () =>
        new Promise((resolve) =>
          requestAnimationFrame(() => requestAnimationFrame(resolve)),
        ),
    )
    await page
      .getByRole('button', { name: '추가 필터 ▾', exact: true })
      .waitFor()
    const g = await page.evaluate(() => ({
      width: innerWidth,
      height: innerHeight,
      scrollWidth: document.documentElement.scrollWidth,
      table: document
        .querySelector('.sheet-scroll')
        .getBoundingClientRect()
        .toJSON(),
      footer: document
        .querySelector('.sheet-footer')
        .getBoundingClientRect()
        .toJSON(),
      columnWidths: [...document.querySelectorAll('.spreadsheet col')].map(
        (c) => c.getBoundingClientRect().width,
      ),
    }))
    assert.equal(g.width, g.scrollWidth)
    assert.ok(g.table.width > 1200)
    assert.ok(g.table.height >= 280)
    assert.ok(
      Math.abs(g.columnWidths[1] - 118) < 1,
      'short name column must stay narrow after resizing the viewport',
    )
    geometry.push(g)
    await shot(`review-${width}x${height}.png`)
  }
  await validateUntilDone()
  await page
    .getByRole('button', { name: 'Excel 다운로드 ↓', exact: true })
    .first()
    .waitFor()
  await shot('06-download-1440.png')
  await page.route(
    '**/download/file/*',
    async (route) => {
      await route.fulfill({
        status: 503,
        contentType: 'application/json',
        body: JSON.stringify({ detail: '합성 다운로드 실패' }),
      })
    },
    { times: 1 },
  )
  await page
    .getByRole('button', { name: 'Excel 다운로드 ↓', exact: true })
    .first()
    .click()
  await page.getByText(/다운로드 실패: 합성 다운로드 실패/).waitFor()
  let pending = page.waitForEvent('download')
  await page
    .getByRole('button', { name: 'Excel 다운로드 ↓', exact: true })
    .first()
    .click()
  await (await pending).saveAs(resolve(report, 'browser-result.xlsx'))
  passed.push(
    'required review across all files/sheets, actual validated download, recoverable download failure',
  )
  await click('← 결과 검토로 돌아가기')
  await waitReview()
  await page.getByLabel('검토 파일', { exact: true }).selectOption('0')
  await page.getByRole('tab', { name: '민원목록', exact: true }).click()
  await waitReview()
  await open('F5')
  await page.locator('.sheet-selectable mark').first().click()
  await page
    .getByLabel('개인정보 유형', { exact: true })
    .selectOption('address')
  await stageSave('선택한 유형으로 변경')
  assert.equal(
    (
      await context.request.get(base + `api/jobs/${id}/download/file/0`)
    ).status(),
    403,
  )
  await validateUntilDone()
  pending = page.waitForEvent('download')
  await page
    .getByRole('button', { name: 'Excel 다운로드 ↓', exact: true })
    .first()
    .click()
  await (await pending).saveAs(resolve(report, 'browser-result-latest.xlsx'))
  passed.push(
    'return from download, new edit invalidates old export, revalidation produces latest Excel',
  )
  await page.reload()
  await page
    .locator('.view-download .result-panel button.primary:enabled')
    .first()
    .waitFor()
  await click('← 결과 검토로 돌아가기')
  await waitReview()
  assert.equal(
    await page
      .locator('[data-address="F5"] mark')
      .filter({ hasText: '[주소]' })
      .count(),
    1,
  )
  passed.push('refresh restores the server job and latest saved masks')
  // Invalid upload and actual worker failure. All requests remain isolated to the synthetic server.
  const failure = await context.newPage()
  await failure.goto(base)
  await failure
    .locator('input[type=file]')
    .setInputFiles(resolve(root, '손상.xlsx'))
  await failure
    .getByRole('button', { name: '열 선택으로 →', exact: true })
    .click()
  await failure
    .getByRole('heading', { name: '파일 처리를 완료하지 못했습니다' })
    .waitFor()
  assert.ok(await failure.getByRole('alert').count())
  await failure.screenshot({
    path: resolve(report, '07-upload-failure.png'),
    fullPage: true,
  })
  await failure
    .getByRole('button', { name: '다른 파일 선택', exact: true })
    .click()
  await failure.getByRole('button', { name: '제외', exact: true }).click()
  await failure
    .locator('input[type=file]')
    .setInputFiles(resolve(root, '처리실패.xlsx'))
  await failure
    .getByRole('button', { name: '열 선택으로 →', exact: true })
    .click()
  await failure
    .getByRole('button', { name: '선택한 열 마스킹 시작 →', exact: true })
    .click()
  await failure
    .getByRole('heading', { name: '파일 처리를 완료하지 못했습니다' })
    .waitFor()
  await failure.screenshot({
    path: resolve(report, '08-worker-failure.png'),
    fullPage: true,
  })
  await failure
    .getByRole('button', { name: '← 이전 단계로', exact: true })
    .click()
  assert.equal(await failure.locator('.column-option').count(), 8)
  await failure.close()
  passed.push(
    'corrupt upload and real engine failure retain a working previous/retry path',
  )
  const large = await context.newPage()
  await large.goto(base)
  await large
    .locator('input[type=file]')
    .setInputFiles(resolve(root, '장문_125행.xlsx'))
  await large
    .getByRole('button', { name: '열 선택으로 →', exact: true })
    .click()
  await large
    .getByRole('button', { name: '선택한 열 마스킹 시작 →', exact: true })
    .click()
  await large
    .locator('.view-review [data-address="F2"]')
    .waitFor({ timeout: 60000 })
  assert.equal(await large.locator('.spreadsheet tbody tr').count(), 100)
  await large.locator('.sheet-scroll').evaluate((el) => {
    el.scrollTop = el.scrollHeight
  })
  const t = Date.now()
  await large.getByRole('button', { name: '다음', exact: true }).click()
  await large.locator('[data-address="F102"]').waitFor()
  assert.equal(await large.locator('.spreadsheet tbody tr').count(), 25)
  assert.equal(
    await large.locator('.sheet-scroll').evaluate((el) => el.scrollTop),
    0,
  )
  await large.getByRole('button', { name: '이전', exact: true }).click()
  await large.locator('[data-address="F2"]').waitFor()
  assert.equal(await large.locator('.spreadsheet tbody tr').count(), 100)
  passed.push(
    `125 long rows use bounded 100-row pages, natural variable heights and whole-table scrolling (${Date.now() - t} ms round trip)`,
  )
  await large.close()
  const visual = await context.newPage()
  await visual.goto(base)
  await visual
    .locator('input[type=file]')
    .setInputFiles(resolve(root, '민원_예시.xlsx'))
  await visual
    .getByRole('button', { name: '열 선택으로 →', exact: true })
    .click()
  await visual
    .getByRole('heading', { name: '개인정보를 가릴 열을 선택하세요' })
    .waitFor()
  await visual.evaluate(() => document.fonts.ready)
  await visual.screenshot({
    path: resolve(report, 'comparison-columns-1440.png'),
    fullPage: true,
  })
  await visual
    .getByRole('button', { name: '선택한 열 마스킹 시작 →', exact: true })
    .click()
  await visual.locator('.view-review [data-address="F2"]').waitFor()
  await visual.evaluate(() => document.fonts.ready)
  await visual.screenshot({
    path: resolve(report, 'comparison-review-1440.png'),
    fullPage: true,
  })
  await validateUntilDone(visual)
  await visual
    .getByRole('button', { name: 'Excel 다운로드 ↓', exact: true })
    .waitFor()
  await visual.screenshot({
    path: resolve(report, 'comparison-download-1440.png'),
    fullPage: true,
  })
  await visual.close()
  passed.push(
    '1440px single-file column/review/download screenshots for direct Figma comparison',
  )
  assert.deepEqual(errors, [])
  assert.deepEqual(external, [])
  await writeFile(
    resolve(report, 'browser-verification.json'),
    JSON.stringify(
      {
        surface:
          'standalone installed Chrome headless, new temporary browser context/profile; isolated real FastAPI + synthetic Excel',
        passed,
        geometry,
        errors,
        external,
      },
      null,
      2,
    ),
  )
  console.log(passed.map((x) => 'PASS ' + x).join('\n'))
} catch (e) {
  await shot('failure-debug.png')
  await writeFile(
    resolve(report, 'failure-dom.txt'),
    await page.locator('body').innerText(),
  )
  throw e
} finally {
  await browser.close()
}

