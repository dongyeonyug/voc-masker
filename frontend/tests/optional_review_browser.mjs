import {pathToFileURL} from 'node:url'
import {resolve} from 'node:path'
import {writeFile} from 'node:fs/promises'
import assert from 'node:assert/strict'
const [base,root,modulePath,report]=process.argv.slice(2)
const {chromium}=await import(pathToFileURL(modulePath))
const browser=await chromium.launch({executablePath:'C:/Program Files/Google/Chrome/Application/chrome.exe',headless:true})
const context=await browser.newContext({viewport:{width:1440,height:1000},acceptDownloads:true}),page=await context.newPage(),errors=[],passed=[]
page.on('pageerror',e=>errors.push(e.message))
const click=name=>page.getByRole('button',{name,exact:true}).click()
const json=async path=>{const r=await context.request.get(base+path);assert.equal(r.status(),200);return r.json()}
const ready=()=>page.locator('.view-review [data-address="F2"]').waitFor()
let id
const records=async()=>{
 const first=await json(`api/jobs/${id}/review/grid?file=0`),all=[]
 for(const f of first.layout)for(const s of f.sheets){const snap=await json(`api/jobs/${id}/review/grid?file=${f.file_idx}&sheet=${encodeURIComponent(s.sheet)}`);for(const row of snap.rows)for(const c of row.cells)all.push([f.file_idx,s.sheet,c.address,c.confirmed,c.needs_review])}
 return all
}
const open=async address=>{await page.locator(`[data-address="${address}"]`).locator('..').getByRole('button',{name:/행 수정/}).click();await page.getByRole('dialog').waitFor();await page.getByLabel('수정할 셀',{exact:true}).selectOption(address)}
const saveClose=async()=>{await page.getByRole('dialog').getByRole('button',{name:'저장 후 닫기',exact:true}).click();await page.getByRole('dialog').waitFor({state:'hidden'})}
const toDownload=async()=>{
 await click('다운로드로 이동 →');await page.locator('.view-download .result-panel button.primary:enabled').first().waitFor()
 const text=await page.locator('.result-panel').innerText();assert.ok(text.includes('마스킹 결과 파일이 준비되었습니다'));assert.ok(!text.includes('검토 완료'))
 assert.equal(await page.getByRole('dialog').count(),0);assert.equal(await page.locator('input[type=checkbox]:visible').count(),0);assert.equal(await page.locator('.sheet-issues').count(),0)
}
const download=async name=>{const pending=page.waitForEvent('download');await page.getByRole('button',{name:'Excel 다운로드 ↓',exact:true}).first().click();await(await pending).saveAs(resolve(report,name))}
try{
 await page.goto(base);await page.locator('input[type=file]').setInputFiles([resolve(root,'민원_합성.xlsx'),resolve(root,'다른_합성.xlsx')]);await click('열 선택으로 →')
 await page.getByRole('checkbox',{name:'성명 마스킹 선택',exact:true}).uncheck();await page.getByRole('checkbox',{name:'연락처 마스킹 선택',exact:true}).uncheck()
 await click('선택한 열 마스킹 시작 →');await ready();id=new URL(page.url()).searchParams.get('review_job')
 const initial=await records();assert.equal(initial.filter(x=>x[3]).length,0);assert.ok(initial.filter(x=>x[4]).length>0)
 const job=await json(`api/jobs/${id}`);assert.equal(job.files.length,2);assert.equal(job.column_actions.find(c=>c.file_idx===0&&c.sheet==='민원목록'&&c.col_key==='C').mode,'keep')
 await page.route('**/api/health',route=>route.fulfill({status:200,contentType:'application/json',body:JSON.stringify({capabilities:{optional_review:false}})}),{times:1})
 await click('다운로드로 이동 →');await page.getByText(/현재 처리 서버가 이전 다운로드 정책/).waitFor()
 assert.equal(await page.locator('.view-review').count(),1);assert.deepEqual(await records(),initial)
 passed.push('Old running server is identified explicitly; current job and review state remain intact')
 await page.screenshot({path:resolve(report,'review-unconfirmed.png'),fullPage:true});await toDownload();await download('zero-review.xlsx');assert.deepEqual(await records(),initial)
 for(const path of ['download/file/1','download/combined','download']){const r=await context.request.get(base+`api/jobs/${id}/`+path);assert.equal(r.status(),200);assert.ok((await r.body()).length>0)}
 passed.push('Zero confirmations: UI and individual/combined/ZIP downloads succeed across 2 files / 3 sheets, including excluded PII columns; review states unchanged')
 await page.screenshot({path:resolve(report,'download-unconfirmed.png'),fullPage:true})
 await click('← 결과 검토로 돌아가기');await ready();await open('F4');await page.getByRole('dialog').getByRole('button',{name:'검토 확인',exact:true}).click();await saveClose()
 const partial=await records();assert.equal(partial.filter(x=>x[3]).length,1);assert.ok(partial.filter(x=>x[4]).length>0)
 await toDownload();await download('some-review.xlsx');assert.deepEqual(await records(),partial);passed.push('One explicit confirmation: download succeeds; other cells stay unreviewed; no extra acknowledgements')
 await click('← 결과 검토로 돌아가기');await ready();await open('F5')
 await page.locator('.sheet-selectable').evaluate(el=>{const w=document.createTreeWalker(el,NodeFilter.SHOW_TEXT);let n;while(n=w.nextNode()){const i=n.textContent.indexOf('추가합성어');if(i>=0){const r=document.createRange();r.setStart(n,i);r.setEnd(n,i+5);getSelection().removeAllRanges();getSelection().addRange(r);el.dispatchEvent(new MouseEvent('mouseup',{bubbles:true}));return}}throw Error('missing dummy text')})
 await page.getByLabel('개인정보 유형',{exact:true}).selectOption('email');await page.getByRole('dialog').getByRole('button',{name:'선택 영역 가리기',exact:true}).click()
 await page.route('**/review/grid/edit',route=>route.fulfill({status:503,contentType:'application/json',body:JSON.stringify({detail:'합성 저장 실패'})}),{times:1})
 await page.getByRole('dialog').getByRole('button',{name:'저장 후 닫기',exact:true}).click();await page.getByRole('dialog').getByText(/저장 실패:/).waitFor();assert.ok((await page.locator('.sheet-selectable').innerText()).includes('[이메일]'))
 await page.route('**/review/grid/edit',async route=>{const response=await route.fetch();await new Promise(r=>setTimeout(r,400));await route.fulfill({response})},{times:1})
 await page.getByRole('dialog').getByRole('button',{name:'저장 후 닫기',exact:true}).click();await page.getByRole('dialog').getByText('저장 중…',{exact:true}).waitFor();assert.equal(await page.locator('.sheet-footer button.primary').isDisabled(),true);await page.getByRole('dialog').waitFor({state:'hidden'})
 assert.equal((await context.request.get(base+`api/jobs/${id}/download/file/0`)).status(),403)
 const edited=await records();await toDownload()
 await page.route('**/download/file/0',route=>route.fulfill({status:503,contentType:'application/json',body:JSON.stringify({detail:'합성 다운로드 실패'})}),{times:1})
 await page.getByRole('button',{name:'Excel 다운로드 ↓',exact:true}).first().click();await page.getByText(/다운로드 실패: 합성 다운로드 실패/).waitFor();await download('latest-edit.xlsx');assert.deepEqual(await records(),edited)
 await click('← 결과 검토로 돌아가기');await ready();assert.equal(await page.locator('[data-address="F5"] mark').filter({hasText:'[이메일]'}).count(),1)
 passed.push('Latest saved manual edit regenerated; navigation disabled during save; save/download errors recover by retry; old export blocked until regeneration; review flags unchanged')
 assert.deepEqual(errors,[]);await writeFile(resolve(report,'browser-verification.json'),JSON.stringify({surface:'Standalone Chrome, temporary profile, isolated real API + synthetic Excel',passed,errors,initialUnreviewed:initial.filter(x=>x[4]).length,partialConfirmed:partial.filter(x=>x[3]).length,finalUnreviewed:edited.filter(x=>x[4]).length},null,2));console.log(passed.map(x=>'PASS '+x).join('\n'))
}catch(e){await page.screenshot({path:resolve(report,'failure.png'),fullPage:true});throw e}finally{await browser.close()}
