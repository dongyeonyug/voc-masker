"""Isolated Chrome regression using only synthetic workbooks and a temporary browser profile."""
from pathlib import Path
import json, os, socket, subprocess, sys, tempfile, time, urllib.request
from openpyxl import Workbook, load_workbook
sys.stdout.reconfigure(encoding='utf-8')
repo=Path(__file__).resolve().parents[2]
report=repo/'artifacts'/'optional-review'; report.mkdir(parents=True,exist_ok=True)
with tempfile.TemporaryDirectory(prefix='voc-improved-browser-') as tmp:
 root=Path(tmp)
 headers=['접수번호','성명','연락처','접수일','제목','본문','처리부서','처리상태']
 bodies=[
  '안녕하세요. 김합성입니다.\n지난주 취소한 승차권의 환불이 아직 확인되지 않았습니다.\n결제 취소 진행 상황과 예상 환불일을 알려주세요.\n연락처는 010-0000-0000입니다. 확인 부탁드립니다.',
  '어제 부산역을 이용한 이민원입니다.\n승강기 고장으로 짐을 들고 계단을 이용해야 했습니다. '+('정확한 안내와 대체 이동 경로를 알려주세요. '*50)+'\n답변은 demo@example.test로 부탁드립니다. [공지]는 일반 텍스트입니다.',
  '주말에 열차를 이용하면서 환승 안내가 부족해 불편했습니다.\n표지판 위치와 안내방송 내용을 개선해 주시면 좋겠습니다.\n개인정보가 탐지되지 않은 내용도 그대로 확인할 수 있습니다.',
  '😀 추가합성어 추가합성어, 김합성에게 연락해주세요. 일반 [안내] 문구와 <img src=x onerror=alert(1)>도 텍스트입니다. '+('장문민원 '*20)
 ]
 for filename,n in [('민원_합성.xlsx',4),('다른_합성.xlsx',2)]:
  wb=Workbook();ws=wb.active;ws.title='민원목록';ws.append(headers)
  for i in range(n): ws.append([f'접수-{i+1}', '김합성','010-0000-0000','2026-10-16',['승차권 환불 처리 문의','역사 승강기 고장 및 안내 요청','열차 이용 안내 개선 요청','분실물 확인 요청'][i],bodies[i],'고객지원','접수'])
  if n==4:
   extra=wb.create_sheet('보조');extra.append(headers);extra.append(['별도-1','박테스트','010-1111-2222','2026-10-16','보조시트 문의','다른 시트의 고유 합성 문장입니다. 선택 상태와 수정 내용이 섞이지 않아야 합니다.','시설','대기'])
  wb.save(root/filename);wb.close()
 visual=load_workbook(root/'민원_합성.xlsx'); del visual['보조']
 visual.active['F3']='어제 부산역을 이용한 이민원입니다.\n승강기 고장으로 짐을 들고 계단을 이용해야 했습니다.\n고장 안내를 찾기 어려웠고 대체 이동 경로도 몰랐습니다.\n수리 일정과 이동 지원 방법을 안내해 주세요.\n답변은 demo@example.test로 부탁드립니다.'
 visual.save(root/'민원_예시.xlsx');visual.close()
 wb=Workbook();ws=wb.active;ws.title='장문';ws.append(headers)
 for i in range(125): ws.append([f'대량-{i+1}','김합성','010-0000-0000','2026-10-16','긴 민원',bodies[1]+('긴문자열'*150 if i==4 else ''),'시설','접수'])
 wb.save(root/'장문_125행.xlsx');wb.close()
 wb=Workbook();ws=wb.active;ws.append(headers);ws.append(['오류','김합성','010-0000-0000','2026-10-16','처리 실패','실패유도 합성 문장입니다. 개인정보 처리중 실패 검증을 위한 테스트 데이터입니다.','테스트','대기']);wb.save(root/'처리실패.xlsx');wb.close()
 (root/'손상.xlsx').write_bytes(b'invalid synthetic xlsx')
 engine=root/'models'/'synthetic';engine.mkdir(parents=True)
 (engine/'engine.json').write_text(json.dumps({'name':'synthetic-ui-engine','version':'test','adapter':'custom','types':['name','phone','email']}),encoding='utf-8')
 (engine/'adapter.py').write_text('from app.engines.regex_only import Engine as Base\nfrom app.engines.base import Span, resolve_overlaps\nimport time,re\nclass Engine(Base):\n types=Base.types+("name",)\n def __init__(self,path,params): pass\n def detect(self,texts):\n  time.sleep(.4)\n  if any("실패유도" in t for t in texts): raise RuntimeError("합성 엔진 실패")\n  return [resolve_overlaps(self._one(t)+[Span(m.start(),m.end(),"name",.99) for m in re.finditer("김합성|이민원|박테스트",t)]) for t in texts]\n',encoding='utf-8')
 with socket.socket() as sock: sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
 env={**os.environ,'VOCMASK_DATA_DIR':str(root/'data'),'VOCMASK_MODELS_DIR':str(root/'models'),'PYTHONIOENCODING':'utf-8'}
 with (report/'browser-server.log').open('w',encoding='utf-8') as log:
  server=subprocess.Popen([sys.executable,'-m','uvicorn','app.main:create_app','--factory','--host','127.0.0.1','--port',str(port)],cwd=repo/'backend',env=env,stdout=log,stderr=log)
  try:
   base=f'http://127.0.0.1:{port}/'
   for _ in range(100):
    try:
     with urllib.request.urlopen(base+'api/health',timeout=1): break
    except OSError: time.sleep(.1)
   else: raise RuntimeError('test server unavailable')
   module=Path(os.environ.get('VOC_UI_BROWSER_MODULE', str(Path(tempfile.gettempdir())/'voc-browser-tools/node_modules/playwright/index.mjs')))
   if not module.is_file(): raise RuntimeError('Playwright missing. Run npm install --prefix "%TEMP%/voc-browser-tools" playwright --no-save --ignore-scripts, or set VOC_UI_BROWSER_MODULE.')
   subprocess.run(['node',str(repo/'frontend/tests/optional_review_browser.mjs'),base,str(root),str(module),str(report)],check=True)
   for name in ['zero-review.xlsx','some-review.xlsx','latest-edit.xlsx']:
    output=load_workbook(report/name);source=load_workbook(root/'민원_합성.xlsx')
    assert output.sheetnames==source.sheetnames
    for sheet in source:
     assert (output[sheet.title].max_row,output[sheet.title].max_column)==(sheet.max_row,sheet.max_column)
    assert output.worksheets[0]['B2'].value==source.worksheets[0]['B2'].value
    assert output.worksheets[0]['C2'].value==source.worksheets[0]['C2'].value
    assert output.worksheets[0]['G2'].value==source.worksheets[0]['G2'].value
    if name=='latest-edit.xlsx': assert '[\uC774\uBA54\uC77C]' in output.worksheets[0]['F5'].value
    output.close();source.close()
   print('PASS actual Excel values, latest edit, excluded columns and workbook structure')
  finally:
   if os.name=='nt': subprocess.run(['taskkill','/PID',str(server.pid),'/T','/F'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
   else: server.terminate()
   server.wait(timeout=10)
