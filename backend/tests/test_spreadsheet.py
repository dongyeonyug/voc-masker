"""Synthetic-data integration tests for full-workbook review and export gates.

Run: backend/.venv/Scripts/python.exe -m unittest discover -s backend/tests -p test_spreadsheet.py -v
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import io
import socket
import threading
import unittest
import urllib.request
import urllib.parse
import urllib.error
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException
from openpyxl import Workbook, load_workbook

from app import config
from app.api.routes import download_one, download_combined, download_zip
from app.engines.regex_only import Engine
from app.jobs.review import ReviewService
from app.jobs.runner import JobRunner
from app.store import models


class SpreadsheetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="voc_grid_", ignore_cleanup_errors=True)
        root = Path(self.temp.name)
        self.paths = config.Paths()
        self.paths.data = root / "data"
        self.paths.uploads = self.paths.data / "uploads"
        self.paths.work = self.paths.data / "work"
        self.paths.outputs = self.paths.data / "outputs"
        self.paths.app_db = self.paths.data / "app.db"
        self.paths.ensure()
        self.session = models.make_session_factory(self.paths.app_db_url)
        self.runner = JobRunner(self.paths, self.session, lambda _: Engine())
        self.review = ReviewService(self.paths, self.runner)
        self.src = root / "합성검증.xlsx"
        wb = Workbook()
        ws = wb.active
        ws.title = "접수"
        ws.append(["번호", "메모", "메모", None, "분류"])
        ws.append([1, "😀 홍길동의 문의입니다. 연락 010-1234-5678 담당자 김철수에게 회신 바랍니다.", "유지할 내용", "010-7654-1234", "시설"])
        ws.append([2, "장문 " + "안내 개선 요청. " * 200, None, "", "문의"])
        ws.append([3, "특수 문자 <>&\" 줄바꿈\n내용", None, None, "분류"])
        ws.row_dimensions[3].hidden = True
        ws.column_dimensions["C"].hidden = True
        ws.merge_cells("C4:D4")
        extra = wb.create_sheet("보조")
        extra.append(["식별자", "설명"])
        extra.append([10, "단순 안내 내용"])
        extra.sheet_state = "hidden"
        wb.save(self.src)
        wb.close()
        self.job = self.start(self.src, {(0, "접수", "B"): "freetext"})
        self.request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(runner=self.runner, review=self.review)))

    def tearDown(self):
        self.session.kw["bind"].dispose()
        self.temp.cleanup()

    def start(self, path, overrides=None):
        job = self.runner.create([(path, path.name)], overrides=overrides)
        deadline = time.monotonic() + 20
        while job.status in ("queued", "running") and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(job.status, "done", job.error)
        return job

    def snap(self):
        return self.review.grid(self.job.id, 0, "접수")

    def cell(self, address):
        return next(c for r in self.snap()["rows"] for c in r["cells"] if c["address"] == address)

    def edit(self, address, **kwargs):
        c = self.cell(address)
        return self.review.grid_edit(self.job.id, 0, "접수", c["row"], c["col_index"], c["revision"], **kwargs)

    def mask(self, address, text, typ):
        c = self.cell(address)
        start = c["display"].index(text)
        self.edit(address, start=start, end=start+len(text), typ=typ)

    def settle(self):
        self.mask("D2", "010-7654-1234", "phone")
        for f in self.snap()["layout"]:
            for sheet in f["sheets"]:
                snap = self.review.grid(self.job.id, f["file_idx"], sheet["sheet"])
                for row in snap["rows"]:
                    for c in row["cells"]:
                        if c["needs_review"] and not c["suspect"]:
                            self.review.grid_edit(self.job.id, f["file_idx"], sheet["sheet"], c["row"], c["col_index"], c["revision"], acknowledge=True)

    def test_full_structure_and_mask_metadata(self):
        snap = self.snap()
        cols = snap["layout"][0]["sheets"][0]["columns"]
        self.assertEqual([c["header"] for c in cols], ["번호", "메모", "메모", "", "분류"])
        self.assertEqual([c["col_key"] for c in cols], list("ABCDE"))
        self.assertEqual([r["row"] for r in snap["rows"]], [2, 3, 4])
        self.assertTrue(snap["rows"][1]["hidden"])
        self.assertEqual(len(snap["rows"][0]["cells"]), 5)
        self.assertEqual(len(self.review.grid(self.job.id, 0, "보조")["rows"]), 1)
        self.assertIn("[전화번호]", self.cell("B2")["display"])
        self.assertNotIn("010-1234-5678", json.dumps(snap, ensure_ascii=False))
        self.assertTrue(self.cell("D2")["suspect"])
        self.assertFalse(self.cell("A2")["masked"])
        self.assertFalse(self.cell("D4")["editable"])
        self.assertGreater(len(self.cell("B3")["display"]), 1500)

    def test_multiple_manual_spans_unicode_offsets_and_restore(self):
        before = self.cell("B2")
        self.mask("B2", "홍길동", "name")
        self.mask("B2", "김철수", "name")
        after = self.cell("B2")
        self.assertEqual(after["display"], before["display"].replace("홍길동", "[이름]").replace("김철수", "[이름]"))
        self.assertEqual(len(after["undo"]), 2)
        self.assertTrue(after["manual"])
        # A fresh service models the new request following a browser refresh.
        other = ReviewService(self.paths, self.runner).grid(self.job.id, 0, "접수")
        self.assertEqual(other["rows"][0]["cells"][1]["display"], after["display"])
        self.assertNotIn("홍길동", json.dumps(other["edits"], ensure_ascii=False))
        # 수정 이력에서 해당 칸으로 이동하려면 파일 번호·시트·행·열이 모두 필요하다
        self.assertTrue(all({"file_idx", "sheet", "row_no", "col_key"} <= set(e) for e in other["edits"]))
        self.assertEqual(other["edits"][0]["file_idx"], 0)
        self.edit("B2", undo=after["undo"][-1]["id"])
        self.assertIn("김철수", self.cell("B2")["display"])
        self.assertNotIn("홍길동", self.cell("B2")["display"])

    def test_confirmation_survives_other_cell_edit_and_numeric_type_is_preserved(self):
        self.edit('B3', acknowledge=True)
        self.assertTrue(self.cell('B3')['confirmed'])
        self.mask('B2', '홍길동', 'name')
        self.assertTrue(self.cell('B3')['confirmed'])
        self.settle()
        result = self.review.validate_grid(self.job.id, rebuild=True)
        self.assertTrue(result['ok'], result)
        wb = load_workbook(self.job.files[0].out_path)
        try:
            self.assertEqual(wb['접수']['A2'].value, 1)
            self.assertEqual(wb['접수']['A2'].data_type, 'n')
        finally:
            wb.close()

    def test_stale_invalid_overlapping_selection_rejected(self):
        old = self.cell("B2")
        self.mask("B2", "홍길동", "name")
        with self.assertRaises(ValueError):
            self.review.grid_edit(self.job.id, 0, "접수", 2, 2, old["revision"], start=0, end=1, typ="name")
        c = self.cell("B2")
        pos = c["display"].index("[이름]")
        for start, end in [(pos, pos+2), (-1, 2), (0, 99999), (5, 5)]:
            with self.assertRaises(ValueError):
                self.edit("B2", start=start, end=end, typ="name")
        with self.assertRaises(ValueError):
            self.edit("D2", acknowledge=True)
        with self.assertRaises(ValueError):
            self.edit("B2", undo=999999)

    def test_validation_export_and_all_download_gates(self):
        for route, args in [(download_one, (0,)), (download_combined, ()), (download_zip, ())]:
            with self.assertRaises(HTTPException) as caught:
                route(self.request, self.job.id, *args)
            self.assertEqual(caught.exception.status_code, 403)
        before = self.review.grid(self.job.id)['overall']
        self.assertTrue(self.review.validate_grid(self.job.id, rebuild=True)['ok'])
        self.assertEqual(self.review.grid(self.job.id)['overall']['confirmed'], before['confirmed'])
        self.assertGreater(self.review.grid(self.job.id)['overall']['review'], 0)
        self.assertEqual(download_one(self.request, self.job.id, 0).status_code, 200)
        self.mask("B2", "홍길동", "name")
        self.settle()
        result = self.review.validate_grid(self.job.id, rebuild=True)
        self.assertTrue(result["ok"], result)
        self.assertTrue(self.review.validate_grid(self.job.id)["ok"])
        wb = load_workbook(self.job.files[0].out_path)
        src = load_workbook(self.src)
        try:
            self.assertEqual(wb.sheetnames, src.sheetnames)
            for name in wb.sheetnames:
                self.assertEqual((wb[name].max_row, wb[name].max_column), (src[name].max_row, src[name].max_column))
            self.assertEqual(wb["접수"]["B2"].value, self.cell("B2")["display"])
            self.assertEqual(wb["접수"]["D2"].value, self.cell("D2")["display"])
            self.assertEqual(wb["접수"]["C2"].value, "유지할 내용")
            self.assertEqual(str(wb["접수"].merged_cells), "C4:D4")
            self.assertTrue(wb["접수"].row_dimensions[3].hidden)
            self.assertTrue(wb["접수"].column_dimensions["C"].hidden)
            self.assertEqual(wb["보조"].sheet_state, "hidden")
        finally:
            wb.close(); src.close()
        self.mask("B2", "김철수", "name")
        self.assertFalse(self.review.validate_grid(self.job.id)["ok"])
        self.edit('B2', acknowledge=True)
        self.assertTrue(self.review.validate_grid(self.job.id, rebuild=True)["ok"])
        wb = load_workbook(self.job.files[0].out_path)
        wb["접수"]["C2"] = "변조된 결과"
        wb.save(self.job.files[0].out_path); wb.close()
        self.assertFalse(self.review.validate_grid(self.job.id)["ok"])

    def test_originals_for_side_by_side_match_mask_pieces(self):
        self.mask("D2", "010-7654-1234", "phone")
        originals = self.review.grid_originals(self.job.id, 0, "접수")["cells"]
        # 키는 "행:열". 값이 없는 칸은 넣지 않는다
        self.assertEqual(originals["2:4"], "010-7654-1234")
        self.assertNotIn("4:4", originals)
        self.assertIn("😀", originals["2:2"])
        # 마스킹 조각을 원문 좌표로 되돌리면 원문과 글자 단위로 일치한다(이모지 포함)
        for row in self.snap()["rows"]:
            for c in row["cells"]:
                text = originals.get(f"{c['row']}:{c['col_index']}", "")
                rebuilt = "".join(text[p["start"]:p["end"]] if p["kind"] == "mask" else p["text"] for p in c["pieces"])
                self.assertEqual(rebuilt, text, c["address"])
        d2 = self.cell("D2")
        mask = next(p for p in d2["pieces"] if p["kind"] == "mask")
        self.assertEqual((mask["start"], mask["end"]), (0, 13))
        with self.assertRaises(LookupError):
            self.review.grid_originals(self.job.id, 0, "없는시트")
        with self.assertRaises(LookupError):
            self.review.grid_originals(self.job.id, 9, "접수")

    def test_formula_rejected_without_exposing_expression(self):
        # Preserve the source expression, but never present it as reviewed output.
        wb = load_workbook(self.src)
        wb["보조"]["C2"] = '=HYPERLINK("https://invalid.example/", "private")'
        wb.save(self.src); wb.close()
        snap = self.review.grid(self.job.id, 0, "보조")
        self.assertNotIn("HYPERLINK", json.dumps(snap, ensure_ascii=False))
        self.assertTrue(any(i["address"] == "C2" for i in snap["issues"]))
        self.assertFalse(self.review.validate_grid(self.job.id, rebuild=True)["ok"])

    def test_source_mismatch_and_macro_limit(self):
        self.settle()
        wb = load_workbook(self.src)
        wb["접수"]["B2"] = "처리 후 원본이 변경된 상황"
        wb.save(self.src); wb.close()
        self.assertFalse(self.cell("B2")["editable"])
        self.assertFalse(self.review.validate_grid(self.job.id, rebuild=True)["ok"])
        # An xlsm input must not silently lose VBA when exported as xlsx.
        renamed = self.src.with_suffix(".xlsm")
        self.src.rename(renamed)
        self.job.files[0].path = renamed
        result = self.review.validate_grid(self.job.id, rebuild=True)
        self.assertTrue(any("VBA" in it["reason"] for it in result["issues"]))

    def test_existing_detection_retype_release_restore_in_grid(self):
        target = next(p for p in self.cell("B2")["pieces"] if p["kind"] == "mask")
        span_id = target["span_id"]
        self.edit("B2", span_id=span_id, span_action="retype", typ="email")
        self.assertIn("[이메일]", self.cell("B2")["display"])
        self.edit("B2", span_id=span_id, span_action="release")
        self.assertTrue(self.cell("B2")["suspect"])
        self.assertEqual(self.cell("B2")["released"][0]["id"], span_id)
        self.edit("B2", span_id=span_id, span_action="restore")
        self.assertFalse(self.cell("B2")["suspect"])
        with self.assertRaises(ValueError):
            self.edit("D2", span_id=span_id, span_action="release")
        self.edit("B2", span_id=span_id, span_action="release")
        self.mask("B2", "010-1234-5678", "phone")
        with self.assertRaises(ValueError):
            self.edit("B2", span_id=span_id, span_action="restore")

    def test_2500_rows_and_different_columns(self):
        path = Path(self.temp.name) / "대량.xlsx"
        wb = Workbook(); ws = wb.active; ws.title = "목록"
        ws.append(["ID", "새 설명", "구분", "비고"])
        for n in range(2500):
            ws.append([n, "안내 요청 내용입니다.", "일반", None])
        wb.save(path); wb.close()
        job = self.start(path, {(0, "목록", "B"): "freetext"})
        start = time.monotonic()
        snap = self.review.grid(job.id, 0, "목록")
        self.assertEqual(len(snap["rows"]), 2500)
        self.assertEqual(snap["rows"][-1]["row"], 2501)
        self.assertEqual(len(snap["rows"][0]["cells"]), 4)
        self.assertLess(time.monotonic()-start, 10, "2500-row snapshot exceeded 10 seconds")

    def test_http_upload_edit_validate_download(self):
        import uvicorn
        from app.main import create_app

        previous = config.PATHS
        config.PATHS = self.paths
        self.paths.models = Path(self.temp.name) / "empty_models"
        try:
            app = create_app()
        finally:
            config.PATHS = previous
        app.state.runner = self.runner
        app.state.review = self.review
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="critical", access_log=False, lifespan="off"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        deadline = time.monotonic()+10
        while not server.started and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(server.started)
        base = f"http://127.0.0.1:{port}"

        def request(path, body=None, content_type=None):
            headers = {"Content-Type": content_type} if content_type else {}
            req = urllib.request.Request(base+path, data=body, headers=headers)
            return urllib.request.urlopen(req, timeout=15)

        try:
            # Real multipart upload, plus a second file with a different column layout.
            extra = Workbook(); extra.active.append(["키", "임의 본문"]); extra.active.append([5, "다른 양식의 안내 문장입니다."])
            content = io.BytesIO(); extra.save(content); extra.close()
            boundary = "voc-synthetic-boundary"
            body = b""
            for name, payload in [("first.xlsx", self.src.read_bytes()), ("second.xlsx", content.getvalue())]:
                body += f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="{name}"\r\nContent-Type: application/vnd.openxmlformats-officedocument.spreadsheetml.sheet\r\n\r\n'.encode() + payload + b"\r\n"
            body += f"--{boundary}--\r\n".encode()
            with request("/api/plans", body, f"multipart/form-data; boundary={boundary}") as response:
                plan = json.load(response)
            overrides = [{"file_idx": 0, "sheet": "접수", "col_key": "B", "verdict": "freetext"},
                         {"file_idx": 1, "sheet": "Sheet", "col_key": "B", "verdict": "freetext"}]
            encoded = urllib.parse.urlencode({"plan_id": plan["plan_id"], "overrides": json.dumps(overrides)}).encode()
            with request("/api/jobs", encoded, "application/x-www-form-urlencoded") as response:
                new_job_id = json.load(response)["job"]["id"]
            new_job = self.runner.get(new_job_id)
            deadline = time.monotonic()+10
            while new_job.status in ("queued", "running") and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual(new_job.status, "done")
            with request(f"/api/jobs/{new_job_id}/review/grid?file=1") as response:
                self.assertEqual(len(json.load(response)["layout"][1]["sheets"][0]["columns"]), 2)

            prefix = f"/api/jobs/{self.job.id}"
            with self.assertRaises(urllib.error.HTTPError) as caught:
                request(prefix+"/download/file/0")
            self.assertEqual(caught.exception.code, 403)
            with self.assertRaises(urllib.error.HTTPError) as caught:
                request(prefix+"/preview/file/0")
            self.assertEqual(caught.exception.code, 403)  # 미리보기도 다운로드와 같은 검증을 거친다
            c = self.cell("B2")
            start = c["display"].index("홍길동")
            edit = {"file": 0, "sheet": "접수", "row": 2, "col": 2, "revision": c["revision"], "start": start, "end": start+3, "type": "name"}
            with request(prefix+"/review/grid/edit", json.dumps(edit).encode(), "application/json") as response:
                self.assertTrue(json.load(response)["ok"])
            self.settle()
            with request(prefix+"/review/validate", b"") as response:
                self.assertTrue(json.load(response)["ok"])
            with request(prefix+"/download/file/0") as response:
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                wb = load_workbook(io.BytesIO(response.read()))
            try:
                self.assertEqual(wb["접수"]["B2"].value, self.cell("B2")["display"])
            finally:
                wb.close()
            with request(prefix+"/preview/file/0?rows=2") as response:
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                preview = json.load(response)
            sheet = preview["sheets"][0]
            self.assertEqual(sheet["name"], "접수")
            self.assertEqual(len(sheet["rows"]), 2)
            self.assertEqual(sheet["rows"][0][0], "번호")
            self.assertEqual(sheet["rows"][1][1], self.cell("B2")["display"])  # 다운로드될 파일의 내용 그대로
            self.assertGreater(sheet["total_rows"], 2)
            self.assertTrue(all(len(r) == sheet["cols_shown"] for r in sheet["rows"]))
            self.assertTrue(any(r[-1] != "" for r in sheet["rows"]))  # 뒤쪽 빈 열은 잘라 낸다
            with request(prefix+"/preview/file/0") as response:
                full = json.load(response)["sheets"][0]
            self.assertEqual(len(full["rows"]), full["total_rows"])  # 기본은 시트 전체 행
            with self.assertRaises(urllib.error.HTTPError) as caught:
                request(prefix+"/preview/file/9")
            self.assertEqual(caught.exception.code, 404)
            with request("/") as response:
                self.assertIn(b'<div id="root">', response.read())
            # All-file validation and fresh combined download, including a skipped-column manual mask.
            for f in self.review.grid(new_job_id)["layout"]:
                for sh in f["sheets"]:
                    snap = self.review.grid(new_job_id, f["file_idx"], sh["sheet"])
                    for row in snap["rows"]:
                        for cell in row["cells"]:
                            if cell["suspect"]:
                                self.review.grid_edit(new_job_id, f["file_idx"], sh["sheet"], cell["row"], cell["col_index"], cell["revision"], start=0, end=len(cell["display"]), typ="phone")
                    snap = self.review.grid(new_job_id, f["file_idx"], sh["sheet"])
                    for row in snap["rows"]:
                        for cell in row["cells"]:
                            if cell["needs_review"] and not cell["suspect"]:
                                self.review.grid_edit(new_job_id, f["file_idx"], sh["sheet"], cell["row"], cell["col_index"], cell["revision"], acknowledge=True)
            result = self.review.validate_grid(new_job_id, rebuild=True)
            self.assertTrue(result["ok"], result)
            new_job.combined_path.write_bytes(b"stale combined output")
            with self.assertRaises(urllib.error.HTTPError) as caught:
                request(f"/api/jobs/{new_job_id}/download/combined")
            self.assertEqual(caught.exception.code, 403)
            self.assertTrue(self.review.validate_grid(new_job_id, rebuild=True)['ok'])
            with request(f"/api/jobs/{new_job_id}/download/combined") as response:
                wb = load_workbook(io.BytesIO(response.read()))
            try:
                values = str([row for ws in wb for row in ws.values])
                self.assertNotIn("010-7654-1234", values)
                self.assertIn("[전화번호]", values)
            finally:
                wb.close()
        finally:
            server.should_exit = True
            thread.join(10)
            sock.close()
            app.state.session_factory.kw["bind"].dispose()


if __name__ == "__main__":
    unittest.main()
