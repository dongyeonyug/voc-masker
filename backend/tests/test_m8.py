"""합성 데이터로 컬럼 정책, 검토 버전, 산출물 검증과 보존을 검사한다."""
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from app import config
from app.core import column_policy
from app.engines import regex_only
from app.jobs.plans import PlanStore
from app.jobs.runner import JobRunner
from app.jobs.review import ReviewService
from app.jobs import retention, safety
from app.store import models
from app.store.work_db import WorkDB

class BrokenEngine(regex_only.Engine):
    def detect(self, texts): raise RuntimeError('합성 테스트 엔진 오류')

class SafetyTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='voc-m8-', ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.paths = config.Paths()
        self.paths.data = self.root / 'data'
        self.paths.uploads = self.paths.data / 'uploads'
        self.paths.work = self.paths.data / 'work'
        self.paths.outputs = self.paths.data / 'outputs'
        self.paths.app_db = self.paths.data / 'app.db'
        self.paths.ensure()
        self.session = models.make_session_factory(self.paths.app_db_url)
        self.runner = JobRunner(self.paths, self.session, lambda _: regex_only.Engine())
        self.review = ReviewService(self.paths, self.runner)

    def tearDown(self):
        self.session.kw['bind'].dispose()
        self.temp.cleanup()

    def sample(self, name='sample.xlsx', headers=None, rows=6):
        path = self.paths.uploads / name
        wb = Workbook(); ws = wb.active; ws.title = '접수'
        ws.append(headers or ['APLCNT_NM', 'TELNO', 'QSTN_CN', 'PRCS_STTS'])
        for i in range(rows): ws.append([f'김가{chr(0xac00+i)}', f'010-1234-{i:04d}', f'합성 테스트 {i}번 문의입니다. 연락은 010-1234-{i:04d} 번호로 주세요. 문장을 보존하는지 확인합니다.', '접수'])
        ws['A2'].font = Font(bold=True, color='112233')
        ws['B2'].fill = PatternFill('solid', fgColor='CCEEFF')
        ws.column_dimensions['A'].width = 22
        wb.save(path); wb.close()
        return path

    def start(self, paths, changes=None):
        plan = PlanStore().create([(p, p.name) for p in paths])
        actions = column_policy.resolve(plan.groups, changes or [])
        job = self.runner.create([(p, p.name) for p in paths], column_actions=actions)
        deadline = time.time() + 10
        while job.status in ('queued', 'running') and time.time() < deadline: time.sleep(.01)
        return plan, job

    def confirm(self, job):
        for row in self.review.list_rows(job.id, limit=200):
            for cell in row['cells']:
                d = self.review.detail(job.id, cell['id'])
                if d['review_required'] and not d['blocked']:
                    self.review.acknowledge(job.id, cell['id'], d['revision'])

    def test_full_partial_preservation_and_revision(self):
        src = self.sample(); original = src.read_bytes()
        plan, job = self.start([src])
        self.assertEqual(job.status, 'done')
        self.assertEqual(plan.to_dict()['groups'][0]['columns'][0]['recommended_mode'], 'full')
        wb = load_workbook(job.files[0].out_path); ws = wb.active
        self.assertEqual(ws['A2'].value, '[이름]'); self.assertEqual(ws['B2'].value, '[전화번호]')
        self.assertIn('[전화번호]', ws['C2'].value); self.assertIn('합성 테스트', ws['C2'].value)
        self.assertEqual(ws['D2'].value, '접수')
        self.assertEqual((ws.max_row, ws.max_column), (7, 4))
        self.assertTrue(ws['A2'].font.bold); self.assertEqual(ws.column_dimensions['A'].width, 22)
        self.assertEqual(ws['B2'].fill.fgColor.rgb[-6:], 'CCEEFF'); wb.close()
        self.assertEqual(src.read_bytes(), original)
        with self.assertRaises(ValueError): self.review.download_guard(job.id)
        self.confirm(job); self.assertTrue(self.review.validate(job.id)['can_download'])
        self.review.download_guard(job.id)
        detail = next(self.review.detail(job.id, c['id']) for r in self.review.list_rows(job.id) for c in r['cells'] if c['col_key'] == 'C')
        self.assertEqual(detail['detection_status'], 'detected')
        added = self.review.add_span(job.id, detail['cell_id'], 0, 2, 'name')
        self.assertGreater(added['span_id'], 0)
        with self.assertRaises(ValueError): self.review.download_guard(job.id)
        # 수정하면 결과 파일이 최신이 아니게 된다. 확인 대상 집계(remaining)는 규칙에 걸린 칸만 센다
        self.assertFalse(self.review.summary(job.id)['workflow']['output_current'])
        with self.assertRaises(ValueError): self.review.acknowledge(job.id, detail['cell_id'], 0)
        self.review.rebuild(job.id); self.confirm(job)
        self.assertTrue(self.review.validate(job.id)['can_download'])
        job.files[0].out_path.write_bytes(b'tampered test artifact')
        with self.assertRaises(ValueError): self.review.download_guard(job.id)

    def test_group_selection_and_excluded_pii(self):
        a, b = self.sample('a.xlsx'), self.sample('b.xlsx')
        c = self.sample('c.xlsx', ['성명', '전화번호', '민원내용', '접수일'])
        plan, job = self.start([a, b, c], [{'group': 'g1', 'col_key': 'A', 'mode': 'keep'}])
        self.assertEqual(len(plan.groups), 2)
        self.assertEqual(job.column_actions[(0, '접수', 'A')]['mode'], 'keep')
        self.assertEqual(job.column_actions[(1, '접수', 'A')]['mode'], 'keep')
        self.assertEqual(job.column_actions[(2, '접수', 'A')]['mode'], 'full')
        before = self.review.summary(job.id)['workflow']
        self.assertGreater(before['remaining'], 0)
        self.assertTrue(self.review.validate(job.id)['can_download'])
        self.review.download_guard(job.id)
        self.assertEqual(self.review.summary(job.id)['workflow']['confirmed'], before['confirmed'])
        with self.assertRaises(ValueError): column_policy.resolve(plan.groups, [{'group': 'g99', 'col_key': 'A', 'mode': 'full'}])
        with self.assertRaises(ValueError): column_policy.resolve(plan.groups, [{'group': 'g1', 'col_key': 'A', 'mode': 'partial'}])

    def test_engine_failure_is_not_no_detection(self):
        self.runner.get_engine = lambda _: BrokenEngine()
        _, job = self.start([self.sample()])
        self.assertEqual(job.status, 'failed')
        self.assertIn('탐지 엔진 실행에 실패', job.error)
        with self.assertRaises(ValueError): self.review.download_guard(job.id)

    def test_full_mask_release_cannot_be_confirmed(self):
        _, job = self.start([self.sample()])
        cell = next(c for r in self.review.list_rows(job.id) for c in r['cells'] if c['col_key'] == 'A')
        d = self.review.detail(job.id, cell['id'])
        self.review.release_span(job.id, d['spans'][0]['id'])
        with self.assertRaises(ValueError): self.review.acknowledge(job.id, cell['id'], 1)
        self.assertTrue(self.review.detail(job.id, cell['id'])['blocked'])

    def test_uncertainty_and_old_db_migration(self):
        src = self.sample(rows=2)
        plan, job = self.start([src])
        self.assertTrue(plan.to_dict()['groups'][0]['columns'][2]['uncertain'])
        # 열 판정이 불확실해도(plan 의 uncertain) 그 열의 모든 칸을 확인 대상으로 세지 않는다.
        # 확인 대상은 규칙에 걸린 칸뿐이다. 이 샘플의 칸은 규칙에 걸리지 않는다
        self.assertEqual(self.review.summary(job.id)['workflow']['remaining'], 0)
        old = self.root / 'old.db'
        with closing(sqlite3.connect(old)) as conn:
            conn.execute('CREATE TABLE cell (id INTEGER PRIMARY KEY, file_idx INTEGER NOT NULL, sheet TEXT NOT NULL, row_no INTEGER NOT NULL, col_index INTEGER NOT NULL, col_key TEXT NOT NULL, text TEXT NOT NULL, processed INTEGER NOT NULL DEFAULT 0)')
            conn.execute("INSERT INTO cell VALUES(1,0,'시트',2,1,'A','합성 기존 기록',1)")
            conn.commit()
        db = WorkDB(old)
        self.assertEqual(db.conn.execute('SELECT text, detection_status FROM cell').fetchone()['text'], '합성 기존 기록')
        self.assertEqual(db.conn.execute('SELECT detection_status FROM cell').fetchone()[0], 'unknown'); db.close()

    def test_purge_preserves_audit_and_removes_upload(self):
        src = self.sample(); _, job = self.start([src])
        self.assertTrue(src.exists())
        retention.purge(self.paths, self.session, job.id)
        self.assertFalse(src.exists())
        self.assertFalse(self.review.db_path(job.id).exists())
        with self.session() as session: self.assertIsNotNone(session.get(models.Job, job.id))

    def test_metadata_and_formula_are_not_silently_approved(self):
        from openpyxl.comments import Comment
        src = self.sample()
        wb = load_workbook(src)
        wb.active['D2'].comment = Comment('합성 개인정보 확인 대상', '합성 작성자')
        wb.active['D3'] = '=A3'
        wb.save(src); wb.close()
        _, job = self.start([src])
        self.confirm(job)
        result = self.review.validate(job.id)
        self.assertFalse(result['can_download'])
        self.assertTrue(any('수식·메모' in b for b in result['blockers']))

    def test_rebuild_failure_invalidates_previous_permission(self):
        from unittest.mock import patch
        _, job = self.start([self.sample()])
        self.confirm(job); self.assertTrue(self.review.validate(job.id)['can_download'])
        with patch('app.jobs.review.excel_io.write_masked', side_effect=OSError('합성 저장 오류')):
            with self.assertRaises(OSError): self.review.rebuild(job.id)
        with self.assertRaises(ValueError): self.review.download_guard(job.id)



    def test_scoped_file_sheet_actions_do_not_change_same_schema_neighbor(self):
        sources = [self.sample('first.xlsx'), self.sample('second.xlsx')]
        plan = PlanStore().create([(p, p.name) for p in sources])
        group = plan.groups[0]
        first, second = group.members
        actions = column_policy.resolve(plan.groups, [
            {'group': group.gid, 'file_idx': first.file_idx, 'sheet': first.sheet, 'col_key': 'C', 'mode': 'keep'},
            {'group': group.gid, 'file_idx': second.file_idx, 'sheet': second.sheet, 'col_key': 'C', 'mode': 'partial'},
        ])
        self.assertEqual(actions[(first.file_idx, first.sheet, 'C')]['mode'], 'keep')
        self.assertEqual(actions[(second.file_idx, second.sheet, 'C')]['mode'], 'partial')
        for invalid in [
            {'group': group.gid, 'file_idx': 999, 'sheet': first.sheet, 'col_key': 'C', 'mode': 'keep'},
            {'group': group.gid, 'file_idx': first.file_idx, 'col_key': 'C', 'mode': 'keep'},
        ]:
            with self.assertRaises(ValueError): column_policy.resolve(plan.groups, [invalid])
        with self.assertRaises(ValueError):
            column_policy.resolve(plan.groups, [
                {'group': group.gid, 'col_key': 'C', 'mode': 'partial'},
                {'group': group.gid, 'file_idx': first.file_idx, 'sheet': first.sheet, 'col_key': 'C', 'mode': 'keep'},
            ])


    def test_optional_review_multi_file_sheet_and_no_implicit_ack(self):
        a, b = self.sample('optional-a.xlsx'), self.sample('optional-b.xlsx')
        wb = load_workbook(a); sheet = wb.active.title; wb.copy_worksheet(wb.active).title = 'extra'; wb.save(a); wb.close()
        _, job = self.start([a,b], [{'group':'g1','col_key':'B','mode':'keep'}])
        def acknowledgements():
            db = self.review.open(job.id)
            try: return ([tuple(r) for r in db.conn.execute('SELECT * FROM review_ack')], db.get_meta('grid_ack', {}), db.edit_count())
            finally: db.close()
        before = acknowledgements()
        initial = self.review.grid(job.id)
        self.assertGreater(initial['overall']['review'], 0)
        self.assertTrue(self.review.validate_grid(job.id, rebuild=True)['ok'])
        self.review.download_guard(job.id)
        self.assertEqual(before, acknowledgements())
        self.assertEqual(initial['overall']['review'], self.review.grid(job.id)['overall']['review'])
        wb = load_workbook(job.files[0].out_path)
        self.assertEqual(wb.sheetnames, [sheet,'extra'])
        self.assertEqual(wb[sheet]['B2'].value, '010-1234-0000'); wb.close()
        cell = next(c for r in self.review.grid(job.id)['rows'] for c in r['cells'] if c['address']=='C2')
        self.review.grid_edit(job.id, 0, sheet, 2, 3, cell['revision'], acknowledge=True)
        partial = acknowledgements()
        self.assertNotEqual(partial, before)
        self.assertTrue(self.review.validate_grid(job.id, rebuild=True)['ok'])
        self.assertEqual(partial, acknowledgements())
        self.assertGreater(self.review.summary(job.id)['workflow']['remaining'], 0)
        # C2 는 규칙에 걸리지 않은 칸이라 확인 대상이 아니다. 확인해 둬도 확인 대상 집계는 늘지 않는다
        self.assertFalse(cell['required'])
        self.assertEqual(self.review.summary(job.id)['workflow']['confirmed'], 0)
        cell = next(c for r in self.review.grid(job.id)['rows'] for c in r['cells'] if c['address']=='C2')
        self.review.grid_edit(job.id, 0, sheet, 2, 3, cell['revision'], start=0, end=2, typ='name')
        with self.assertRaises(ValueError): self.review.download_guard(job.id)
        saved = acknowledgements()
        self.assertTrue(self.review.validate_grid(job.id, rebuild=True)['ok'])
        self.assertEqual(saved, acknowledgements())
        wb = load_workbook(job.files[0].out_path)
        self.assertTrue(wb[sheet]['C2'].value.startswith('[이름]')); wb.close()

    def note_workbook(self, name, rows):
        """정상 시트 '접수' 와, 머리글을 찾을 수 없는 작은 시트 '참고' 가 함께 있는 파일."""
        src = self.sample(name)
        wb = load_workbook(src); note = wb.create_sheet('참고')
        for row in rows: note.append(row)
        wb.save(src); wb.close()
        return src

    def exclude_note_sheet(self, src):
        plan = PlanStore().create([(src, src.name)])
        return [{'group': g.gid, 'file_idx': m.file_idx, 'sheet': m.sheet, 'col_key': c.col_key, 'mode': 'exclude'}
                for g in plan.groups for m in g.members if m.sheet == '참고' for c in g.columns]

    def test_headerless_sheet_blocks_download_only_until_it_is_excluded(self):
        """F1: 머리글 없는 보조 시트를 '처리하지 않음'으로 바꾸면 다운로드가 풀려야 한다."""
        src = self.note_workbook('with-note.xlsx', [['메모 내용']])
        _, blocked = self.start([src])
        self.assertEqual(blocked.status, 'done')
        result = self.review.validate_grid(blocked.id, rebuild=True)
        self.assertFalse(result['ok'])
        # 안내는 어느 시트가 문제인지 알려 줘야 한다
        self.assertTrue(any('참고' in str(i.get('reason', '')) for i in result['issues']), result)
        changes = self.exclude_note_sheet(src)
        self.assertTrue(changes)
        _, job = self.start([src], changes)
        self.assertEqual(job.status, 'done')
        result = self.review.validate_grid(job.id, rebuild=True)
        self.assertTrue(result['ok'], result)
        self.review.download_guard(job.id)
        wb = load_workbook(job.files[0].out_path)
        self.assertEqual(wb.sheetnames, ['접수', '참고'])
        self.assertEqual(wb['참고']['A1'].value, '메모 내용'); wb.close()

    def test_headerless_sheet_that_is_still_processed_stays_blocked(self):
        """시트를 제외한 것이 아니라면 머리글 없는 시트를 조용히 통과시키지 않는다(안전 장치 유지)."""
        src = self.note_workbook('keep-note.xlsx', [['메모 내용']])
        _, job = self.start([src], [{'group': 'g1', 'col_key': 'B', 'mode': 'keep'}])
        self.assertFalse(self.review.validate_grid(job.id, rebuild=True)['ok'])

if __name__ == '__main__': unittest.main()

