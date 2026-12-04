"""고정 양식(제목·질문) 열 정책: 제목·질문만 엔진, 나머지는 원본 유지 + 규칙 기반 경고."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from openpyxl import Workbook, load_workbook
from app import config
from app.core import column_policy
from app.engines import regex_only
from app.jobs.plans import PlanStore
from app.jobs.runner import JobRunner
from app.jobs.review import ReviewService
from app.store import models

HEADERS = ['접수번호', '성명', '제목', '질문', '답변', '처리상태']


class RecordingEngine(regex_only.Engine):
    def __init__(self, seen):
        self.seen = seen

    def detect(self, texts):
        self.seen.extend(texts)
        return super().detect(texts)


class FixedFormTest(unittest.TestCase):
    def setUp(self):
        self._env = os.environ.get('VOCMASK_FIXED_FORM')
        os.environ['VOCMASK_FIXED_FORM'] = '1'
        self.temp = tempfile.TemporaryDirectory(prefix='voc-fixed-', ignore_cleanup_errors=True)
        self.paths = config.Paths()
        self.paths.data = Path(self.temp.name) / 'data'
        self.paths.uploads = self.paths.data / 'uploads'
        self.paths.work = self.paths.data / 'work'
        self.paths.outputs = self.paths.data / 'outputs'
        self.paths.app_db = self.paths.data / 'app.db'
        self.paths.ensure()
        self.session = models.make_session_factory(self.paths.app_db_url)
        self.seen = []
        self.runner = JobRunner(self.paths, self.session, lambda _: RecordingEngine(self.seen))
        self.review = ReviewService(self.paths, self.runner)

    def tearDown(self):
        if self._env is None:
            os.environ.pop('VOCMASK_FIXED_FORM', None)
        else:
            os.environ['VOCMASK_FIXED_FORM'] = self._env
        self.session.kw['bind'].dispose()
        self.temp.cleanup()

    def values(self, headers, i):
        row = {
            '접수번호': f'2026-{i:04d}', '성명': f'김가{chr(0xac00 + i)}',
            '제목': f'열차 지연 문의 {i}', '질문': f'{i}번 열차가 늦었습니다. 010-2222-{i:04d} 로 연락 주세요.',
            '답변': f'홍길동 고객님, 010-3333-{i:04d} 번호로 안내드렸습니다.', '처리상태': '처리완료',
        }
        return [row[h] for h in headers]

    def sample(self, headers=HEADERS, name='fixed.xlsx', rows=6):
        path = self.paths.uploads / name
        wb = Workbook(); ws = wb.active; ws.title = '접수'
        ws.append(headers)
        for i in range(rows):
            ws.append(self.values(headers, i))
        wb.save(path); wb.close()
        return path

    def start(self, path, changes=None):
        plan = PlanStore().create([(path, path.name)])
        actions = column_policy.resolve(plan.groups, changes or [])
        job = self.runner.create([(path, path.name)], column_actions=actions)
        deadline = time.time() + 10
        while job.status in ('queued', 'running') and time.time() < deadline: time.sleep(.01)
        self.assertEqual(job.status, 'done')
        return plan, job

    def cells(self, job, col_key):
        rows = self.review.list_rows(job.id, limit=200)
        return [self.review.detail(job.id, c['id']) for r in rows for c in r['cells'] if c['col_key'] == col_key]

    def confirm(self, job):
        for row in self.review.list_rows(job.id, limit=200):
            for cell in row['cells']:
                d = self.review.detail(job.id, cell['id'])
                if d['review_required'] and not d['blocked']:
                    self.review.acknowledge(job.id, cell['id'], d['revision'])

    def column_recs(self, plan):
        return {c['header_guess']: c for c in plan.to_dict()['groups'][0]['columns']}

    def test_fixed_form_only_title_question_to_engine_and_download_allowed(self):
        src = self.sample()
        plan, job = self.start(src)
        group = plan.to_dict()['groups'][0]
        self.assertFalse(group['form_mismatch'])
        recs = self.column_recs(plan)
        self.assertEqual(recs['성명']['recommended_mode'], 'full')
        self.assertTrue(recs['성명']['required_full'])
        for h in ('제목', '질문'):
            self.assertEqual(recs[h]['recommended_mode'], 'partial')
        for h in ('접수번호', '답변', '처리상태'):
            self.assertEqual((recs[h]['recommended_mode'], recs[h]['uncertain'], recs[h]['scan']), ('keep', False, 'regex_soft'))

        expected = {v for i in range(6) for v in self.values(['제목', '질문'], i)}
        self.assertEqual(set(self.seen), expected)

        wb = load_workbook(job.files[0].out_path); ws = wb.active
        for i in range(6):
            row = self.values(HEADERS, i)
            self.assertEqual(ws.cell(row=i + 2, column=1).value, row[0])
            self.assertEqual(ws.cell(row=i + 2, column=2).value, '[이름]')
            self.assertIn('[전화번호]', ws.cell(row=i + 2, column=4).value)
            self.assertEqual(ws.cell(row=i + 2, column=5).value, row[4])
            self.assertEqual(ws.cell(row=i + 2, column=6).value, row[5])
        wb.close()

        for d in self.cells(job, 'E'):
            self.assertIn('kept_soft_detection', d['flags'])
            self.assertFalse(d['blocked'])
            self.assertTrue(d['review_required'])
            self.assertTrue(all(s['origin'] == 'regex_soft' and s['state'] == 'released' for s in d['spans']))
        for d in self.cells(job, 'A') + self.cells(job, 'F'):
            self.assertEqual(d['flags'], [])
            self.assertFalse(d['review_required'])
        self.confirm(job)
        self.assertTrue(self.review.validate(job.id)['can_download'])
        self.review.download_guard(job.id)

    def test_name_keep_blocks_and_partial_rejected(self):
        src = self.sample()
        plan, job = self.start(src, [{'group': 'g1', 'col_key': 'B', 'mode': 'keep'}])
        for d in self.cells(job, 'B'):
            self.assertIn('excluded_pii', d['flags'])
            self.assertTrue(d['blocked'])
        # 현재 구조(test_m8)와 같이 excluded_pii 는 셀을 blocked(hard)로 표시한다
        self.assertEqual(self.review.summary(job.id)['workflow']['blocked'], 6)
        with self.assertRaises(ValueError):
            column_policy.resolve(plan.groups, [{'group': 'g1', 'col_key': 'B', 'mode': 'partial'}])

    def test_answer_switched_to_partial_is_masked(self):
        src = self.sample()
        _, job = self.start(src, [{'group': 'g1', 'col_key': 'E', 'mode': 'partial'}])
        answers = {self.values(['답변'], i)[0] for i in range(6)}
        self.assertTrue(answers <= set(self.seen))
        wb = load_workbook(job.files[0].out_path); ws = wb.active
        for i in range(6):
            value = ws.cell(row=i + 2, column=5).value
            self.assertIn('[전화번호]', value)
            self.assertNotIn(f'010-3333-{i:04d}', value)
        wb.close()
        for d in self.cells(job, 'E'):
            self.assertNotIn('kept_soft_detection', d['flags'])

    def test_missing_question_is_form_mismatch_and_falls_back(self):
        headers = ['접수번호', '성명', '제목', '답변', '처리상태']
        src = self.sample(headers, name='mismatch.xlsx')
        plan, job = self.start(src)
        group = plan.groups[0]
        self.assertTrue(plan.to_dict()['groups'][0]['form_mismatch'])
        recs = self.column_recs(plan)
        for col in group.columns:
            self.assertEqual(recs[col.header_guess], {**col.to_dict(), **column_policy.recommendation(col)})
            self.assertEqual(recs[col.header_guess]['scan'], 'engine')
        self.assertEqual(recs['답변']['recommended_mode'], 'keep')
        # 기존 동작: 유지 열도 엔진으로 검사한다
        answers = {self.values(['답변'], i)[0] for i in range(6)}
        self.assertTrue(answers <= set(self.seen))
        for d in self.cells(job, 'D'):
            self.assertNotIn('kept_soft_detection', d['flags'])

    def test_english_and_alternate_headers_are_recognised(self):
        # 머리글 이름만 영어·다른 말로 바꾼 파일
        for names, (title, question, answer) in [
            (['접수번호', '성명', 'Title', 'Content', 'Answer', '처리상태'], ('Title', 'Content', 'Answer')),
            (['접수번호', '성명', '건명', '문의내용', '회신', '처리상태'], ('건명', '문의내용', '회신')),
            (['접수번호', '성명', 'SUBJECT', 'Context', 'Reply', '처리상태'], ('SUBJECT', 'Context', 'Reply')),
        ]:
            path = self.paths.uploads / f'alt_{names[2]}.xlsx'
            wb = Workbook(); ws = wb.active; ws.title = '접수'
            ws.append(names)
            for i in range(6):
                ws.append(self.values(HEADERS, i))
            wb.save(path); wb.close()
            plan = PlanStore().create([(path, path.name)])
            group = plan.to_dict()['groups'][0]
            self.assertFalse(group['form_mismatch'], names)
            recs = self.column_recs(plan)
            self.assertEqual(recs[title]['recommended_mode'], 'partial', names)
            self.assertEqual(recs[question]['recommended_mode'], 'partial', names)
            self.assertEqual((recs[answer]['recommended_mode'], recs[answer]['scan']), ('keep', 'regex_soft'), names)

    def two_sheet_workbook(self):
        path = self.paths.uploads / 'two.xlsx'
        wb = Workbook(); ws = wb.active; ws.title = '접수'
        ws.append(HEADERS)
        for i in range(6):
            ws.append(self.values(HEADERS, i))
        ref = wb.create_sheet('참고자료')
        ref.append(HEADERS)
        for i in range(6):
            ref.append([f'참고-{i}', f'박나{chr(0xac00 + i)}', f'참고 제목 {i}', f'참고 질문 {i} 010-9999-{i:04d}', '참고 답변', '참고'])
        wb.save(path); wb.close()
        return path

    def test_excluded_sheet_is_left_untouched_and_not_scanned(self):
        src = self.two_sheet_workbook()
        plan = PlanStore().create([(src, src.name)])
        # 두 시트는 같은 양식이라 한 묶음이다. 참고자료 시트만 제외한다
        self.assertEqual({m.sheet for m in plan.groups[0].members}, {'접수', '참고자료'})
        gid = plan.groups[0].gid
        changes = [{'group': gid, 'file_idx': 0, 'sheet': '참고자료', 'col_key': c.col_key, 'mode': 'exclude'}
                   for c in plan.groups[0].columns]
        actions = column_policy.resolve(plan.groups, changes)
        job = self.runner.create([(src, src.name)], column_actions=actions)
        deadline = time.time() + 10
        while job.status in ('queued', 'running') and time.time() < deadline: time.sleep(.01)
        self.assertEqual(job.status, 'done')
        # 제외한 시트의 글은 엔진에 가지 않는다
        self.assertFalse([t for t in self.seen if '참고' in t])
        self.assertTrue([t for t in self.seen if '열차 지연' in t])
        wb = load_workbook(job.files[0].out_path)
        ws, ref = wb['접수'], wb['참고자료']
        self.assertIn('[전화번호]', ws.cell(row=2, column=4).value)
        for i in range(6):
            self.assertEqual(ref.cell(row=i + 2, column=2).value, f'박나{chr(0xac00 + i)}')
            self.assertIn(f'010-9999-{i:04d}', ref.cell(row=i + 2, column=4).value)
        wb.close()
        # 제외한 시트에서는 경고도 나오지 않는다
        self.assertEqual(self.review.list_rows(job.id, limit=200, sheet='참고자료'), [])
        self.confirm(job)
        self.assertTrue(self.review.validate(job.id)['can_download'])

    def test_excluded_sheet_does_not_leak_into_combined_workbook(self):
        a = self.two_sheet_workbook()
        b = self.sample(name='other.xlsx')
        plan = PlanStore().create([(a, a.name), (b, b.name)])
        group = next(g for g in plan.groups if any(m.sheet == '참고자료' for m in g.members))
        changes = [{'group': group.gid, 'file_idx': 0, 'sheet': '참고자료', 'col_key': c.col_key, 'mode': 'exclude'}
                   for c in group.columns]
        actions = column_policy.resolve(plan.groups, changes)
        job = self.runner.create([(a, a.name), (b, b.name)], column_actions=actions)
        deadline = time.time() + 10
        while job.status in ('queued', 'running') and time.time() < deadline: time.sleep(.01)
        self.assertEqual(job.status, 'done')
        self.assertIsNotNone(job.combined_path)
        wb = load_workbook(job.combined_path)
        text = '\n'.join(str(c.value) for ws in wb.worksheets for row in ws.iter_rows() for c in row if c.value is not None)
        wb.close()
        self.assertNotIn('참고 질문', text)
        self.assertNotIn('010-9999', text)
        self.assertIn('[전화번호]', text)
        # 출처 파일뿐 아니라 시트 이름도 남아, 같은 파일의 시트끼리 구분된다
        wb = load_workbook(job.combined_path)
        first = wb[wb.sheetnames[0]]
        self.assertEqual([first['A1'].value, first['B1'].value], ['출처 파일', '출처 시트'])
        self.assertEqual({first.cell(row=r, column=2).value for r in range(2, first.max_row + 1)}, {'접수'})
        wb.close()
        # 수정 후 다시 만들어도 제외한 시트는 통합본에 들어가지 않는다
        self.review.rebuild(job.id)
        wb = load_workbook(job.combined_path)
        text = '\n'.join(str(c.value) for ws in wb.worksheets for row in ws.iter_rows() for c in row if c.value is not None)
        wb.close()
        self.assertNotIn('010-9999', text)

    def test_combined_single_sheet_group_is_named_after_file_and_sheet(self):
        a = self.two_sheet_workbook()
        b = self.sample(name='other.xlsx')
        plan = PlanStore().create([(a, a.name), (b, b.name)])
        actions = column_policy.resolve(plan.groups, [])
        job = self.runner.create([(a, a.name), (b, b.name)], column_actions=actions)
        deadline = time.time() + 10
        while job.status in ('queued', 'running') and time.time() < deadline: time.sleep(.01)
        wb = load_workbook(job.combined_path)
        first = wb[wb.sheetnames[0]]
        sheets = {first.cell(row=r, column=2).value for r in range(2, first.max_row + 1)}
        wb.close()
        # 양식이 같은 시트들은 한 시트에 모이고, 출처 시트 열로 구분된다
        self.assertEqual(sheets, {'접수', '참고자료'})

    def test_every_column_excluded_is_still_rejected_by_route_rule(self):
        # 모든 열이 제외이거나 유지이면 마스킹할 열이 없다 — routes 가 같은 기준으로 거절한다
        src = self.two_sheet_workbook()
        plan = PlanStore().create([(src, src.name)])
        changes = [{'group': plan.groups[0].gid, 'col_key': c.col_key, 'mode': 'exclude'} for c in plan.groups[0].columns]
        actions = column_policy.resolve(plan.groups, changes)
        self.assertFalse(any(p['mode'] not in ('keep', 'exclude') for p in actions.values()))

    def test_disabled_fixed_form_uses_existing_judgement(self):
        os.environ['VOCMASK_FIXED_FORM'] = '0'
        plan = PlanStore().create([(self.sample(), 'fixed.xlsx')])
        group = plan.groups[0]
        self.assertFalse(plan.to_dict()['groups'][0]['form_mismatch'])
        recs = self.column_recs(plan)
        for col in group.columns:
            self.assertEqual(recs[col.header_guess]['scan'], 'engine')
            self.assertEqual(recs[col.header_guess], {**col.to_dict(), **column_policy.recommendation(col)})
        self.assertEqual(recs['답변']['recommended_mode'], 'keep')


if __name__ == '__main__':
    unittest.main()
