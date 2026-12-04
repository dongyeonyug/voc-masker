"""백엔드 소스 변경 없이 격리된 임시 폴더와 합성 Excel로 HTTP 회귀 검사."""
from pathlib import Path
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from openpyxl import Workbook, load_workbook
from zipfile import ZipFile

repo = Path(__file__).resolve().parents[2]
with tempfile.TemporaryDirectory(prefix='voc-ui-regression-') as tmp:
    root = Path(tmp)
    for filename, warning in [('sample.xlsx', False), ('warning.xlsx', True)]:
        wb = Workbook()
        ws = wb.active
        ws.title = '민원'
        ws.append(['분류', '본문', '답변', '연락처'])
        for i in range(40):
            text = f'합성 테스트 {i}번 민원입니다. 열 선택과 결과 파일 생성을 확인하기 위한 가상의 업무 안내입니다. '
            if warning:
                text += '확인할 숫자 1 2 3 4 5 6 7 8 9 0 1 2 3 입니다.'
            ws.append(['문의', text, text, '010-0000-0000'])
        wb.save(root / filename)
        wb.close()
    wb = Workbook()
    ws = wb.active
    ws.title = '민원'
    ws.append(['REG_DT', 'QSTN_CN', 'PRCS_STTS', 'TELNO'])
    for i in range(3): ws.append(['2026-01-01', f'😀 합성 데이터 {i}번 열차 이용에 관한 문의 문장입니다. 안전한 테스트만 수행하며 실제 민원은 사용하지 않습니다.', '접수', '010-0000-0000'])
    wb.save(root / 'browser.xlsx'); wb.close()
    wb = Workbook(); ws = wb.active; ws.title = '전체 컬럼'
    headers = ['SBJT', 'QSTN_CN', 'APLCNT_NM', 'TELNO', 'CVPL_NO', 'REG_DT', 'RCPT_PATH', 'PRCS_STTS'] + [f'UNKNOWN_{i}' for i in range(32)]
    ws.append(headers)
    for i in range(3): ws.append(['열차 문의', '합성 민원 문장입니다. 개인정보가 없는 가상의 테스트용 안내이며 열 선택 화면의 전체 컬럼 표시를 검사합니다.', '김합성', '010-0000-0000', '예시-0001', '2026-01-01', '홈페이지', '접수'] + ['합성 업무값'] * 32)
    wb.save(root / 'browser-wide.xlsx'); wb.close()
    (root / 'broken.xlsx').write_bytes(b'synthetic invalid Excel')
    engine = root / 'models' / 'slow'
    engine.mkdir(parents=True)
    (engine / 'engine.json').write_text(json.dumps({'name': 'slow-fixture', 'version': 'test', 'adapter': 'custom', 'types': ['phone', 'name']}), encoding='utf-8')
    adapter = 'from app.engines.regex_only import Engine as Base\nimport time\nclass Engine(Base):\n def __init__(self, path, params): self.fail=params.get("fail",False)\n def detect(self, texts):\n  if self.fail: raise RuntimeError("합성 엔진 오류")\n  time.sleep(0.12)\n  return super().detect(texts)\n'
    (engine / 'adapter.py').write_text(adapter, encoding='utf-8')
    failure = root / 'models' / 'z-failed'; failure.mkdir()
    (failure / 'engine.json').write_text(json.dumps({'name': 'failed-fixture', 'version': 'test', 'adapter': 'custom', 'types': ['phone', 'name'], 'params': {'fail': True}}), encoding='utf-8')
    (failure / 'adapter.py').write_text(adapter, encoding='utf-8')
    env = {**os.environ, 'VOCMASK_DATA_DIR': str(root / 'data'), 'VOCMASK_MODELS_DIR': str(root / 'models'), 'PYTHONIOENCODING': 'utf-8'}
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    base = f'http://127.0.0.1:{port}/'
    with (root / 'server.log').open('w', encoding='utf-8') as log:
        server = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'app.main:create_app', '--factory', '--host', '127.0.0.1', '--port', str(port)], cwd=repo / 'backend', env=env, stdout=log, stderr=log)
        try:
            for _ in range(100):
                try:
                    with urllib.request.urlopen(base + 'api/health', timeout=1):
                        break
                except OSError:
                    time.sleep(0.1)
            else:
                raise RuntimeError('테스트 서버 기동 실패')
            if os.environ.get('VOC_UI_BROWSER_MODULE'):
                subprocess.run(['node', str(repo / 'frontend/tests/browser_regression.mjs'), base, str(root), os.environ['VOC_UI_BROWSER_MODULE'], str(Path(tempfile.gettempdir()) / 'voc-ui-browser-report')], check=True)
                sys.exit(0)
            subprocess.run(['node', str(repo / 'frontend/tests/api_regression.mjs'), base, str(root)], check=True)
            wb = load_workbook(root / 'result.xlsx')
            assert '[전화번호]' in wb.active['C2'].value
            assert '합성' in wb.active['B2'].value  # 제외 열은 원본 유지
            wb.close()
            with ZipFile(root / 'results.zip') as archive:
                assert len(archive.namelist()) == 3
            print('PASS 다운로드 Excel의 실제 수정 내용·제외 열 유지·ZIP 구성')
        except Exception:
            print((root / 'server.log').read_text(encoding='utf-8'))
            raise
        finally:
            if os.name == 'nt':
                subprocess.run(['taskkill', '/PID', str(server.pid), '/T', '/F'], capture_output=True)
            else:
                server.terminate()
            server.wait(timeout=10)
