"""Isolated synthetic upload -> actual React DOM -> export integration, without a browser."""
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
sys.stdout.reconfigure(encoding='utf-8')

repo = Path(__file__).resolve().parents[2]
report = repo / 'artifacts' / 'spreadsheet-review'
report.mkdir(parents=True, exist_ok=True)
with tempfile.TemporaryDirectory(prefix='voc-grid-dom-') as tmp:
    root = Path(tmp)
    source = root / 'synthetic.xlsx'
    wb = Workbook(); ws = wb.active; ws.title = '접수'
    ws.append(['REG_DT', 'QSTN_CN', 'PRCS_STTS', 'TELNO'])
    for i in range(3):
        ws.append(['2026-01-01', f'😀 홍길동의 합성 테스트 {i}번 민원입니다. 열차 안내 개선을 요청하는 가상의 문장이며 실제 개인정보를 사용하지 않습니다.', '접수', '010-0000-0000'])
    extra = wb.create_sheet('보조')
    extra.append(['REG_DT', 'QSTN_CN', 'PRCS_STTS', 'TELNO'])
    extra.append(['2026-01-02', '보조 시트의 합성 테스트 문장입니다. 서로 다른 시트로 이동해도 저장한 마스킹과 검토 상태가 유지되는지 확인합니다.', '접수', '010-1111-2222'])
    wb.save(source); wb.close()
    (report / 'synthetic-demo.xlsx').write_bytes(source.read_bytes())
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0)); port = sock.getsockname()[1]
    base = f'http://127.0.0.1:{port}/'
    env = {**os.environ, 'VOCMASK_DATA_DIR': str(root / 'data'), 'VOCMASK_MODELS_DIR': str(root / 'models'), 'PYTHONIOENCODING': 'utf-8'}
    with (report / 'dom-server.log').open('w', encoding='utf-8') as log:
        server = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'app.main:create_app', '--factory', '--host', '127.0.0.1', '--port', str(port)], cwd=repo / 'backend', env=env, stdout=log, stderr=log)
        try:
            for _ in range(100):
                try:
                    with urllib.request.urlopen(base + 'api/health', timeout=1) as r:
                        assert json.load(r)['review_ui'] == 'spreadsheet'
                    break
                except OSError: time.sleep(.1)
            else: raise RuntimeError('Server failed to start')
            subprocess.run(['node', str(repo / 'frontend/tests/grid_dom.mjs'), base, str(source), str(report)], check=True)
            output = load_workbook(report / 'dom-result.xlsx')
            assert '[이메일]' in output.active['B2'].value
            assert output.active['D2'].value == '[전화번호]'
            assert output.active['C2'].value == '접수'
            assert (output.active.max_row, output.active.max_column) == (4, 4)
            assert output.sheetnames == ['접수', '보조']
            output.close()
            print('PASS downloaded XLSX content and workbook structure')
        except Exception:
            print((report / 'dom-server.log').read_text(encoding='utf-8'))
            raise
        finally:
            if os.name == 'nt':
                subprocess.run(['taskkill', '/PID', str(server.pid), '/T', '/F'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                server.terminate()
            server.wait(timeout=10)
