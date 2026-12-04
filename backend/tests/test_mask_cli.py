"""명령줄 도구(mask_cli.py)가 검수 판정 시그니처 변경 뒤에도 실제로 실행되는지 본다.

verify_cell 의 min_score 인자를 없앴을 때 이 CLI 가 TypeError 로 죽었는데
다른 테스트가 CLI 를 한 번도 실행하지 않아 놓친 적이 있다.

실행:  cd backend && python -m tests.test_mask_cli
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from openpyxl import Workbook

BACKEND = Path(__file__).resolve().parents[1]


class MaskCliTest(unittest.TestCase):
    def test_dry_run_with_dummy_engine(self):
        with tempfile.TemporaryDirectory(prefix="voc-cli-", ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            src = root / "in.xlsx"
            wb = Workbook()
            ws = wb.active
            ws.title = "접수"
            ws.append(["접수번호", "제목", "질문"])
            for i in range(40):  # 열 판정에는 값이 어느 정도 있어야 한다
                ws.append([f"R{i}", f"환불 문의 {i}번",
                           f"연락처 010-1234-{i:04d} 메일 user{i}@example.com 로 답변 부탁드립니다. 문의 {i}"])
            wb.save(src)
            wb.close()
            empty_models = root / "models"
            empty_models.mkdir()
            run = subprocess.run(
                [sys.executable, str(BACKEND / "mask_cli.py"), str(src), "--dry", "--models", str(empty_models)],
                capture_output=True, text=True, timeout=120, cwd=str(BACKEND),
            )
            self.assertEqual(run.returncode, 0, run.stdout[-800:] + run.stderr[-800:])
            self.assertNotIn("Traceback", run.stderr)
            self.assertIn("탐지", run.stdout)
            # --dry 는 결과 파일을 만들지 않는다
            self.assertEqual([p.name for p in root.glob("*_마스킹*.xlsx")], [])


if __name__ == "__main__":
    unittest.main()
