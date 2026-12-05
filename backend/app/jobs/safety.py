"""서버 검토·산출물 검증·다운로드 조건. 원문은 검증 기록에 저장하지 않는다."""
from hashlib import sha256
import json
from pathlib import Path
from openpyxl import load_workbook
from ..core import masking, verify
from ..core.column_policy import defaults

POLICY_VERSION = 2

def cell_revision(text, spans):
    return sha256(json.dumps([text, spans], sort_keys=True, ensure_ascii=False).encode()).hexdigest()

def digest(path):
    h = sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()

def review_below_of(db):
    """작업 DB meta 'engine' 에 저장한 유형별 검수 기준표. 없거나 형식이 다르면 None(0.60)."""
    meta = db.get_meta('engine')
    table = meta.get('review_below') if isinstance(meta, dict) else None
    if not isinstance(table, dict):
        return None
    return {str(k): float(v) for k, v in table.items()
            if isinstance(v, (int, float)) and not isinstance(v, bool)}

def excluded_sheets(state) -> set[tuple[str, str]]:
    """'처리하지 않음'으로 둔 시트의 (원본 파일 이름, 시트 이름). 모든 열이 exclude 인 시트다.
    이 시트는 결과 파일에 원본 그대로 있으므로 통합 엑셀에는 넣지 않는다."""
    off: dict[tuple[int, str], bool] = {}
    for (fi, sheet, _col), p in (state.column_actions or {}).items():
        off[(fi, sheet)] = off.get((fi, sheet), True) and p.get('mode') == 'exclude'
    names = {s.idx: s.name for s in state.files}
    return {(names[fi], sheet) for (fi, sheet), gone in off.items() if gone and fi in names}

def policy_for(state, cell):
    policies = state.column_actions or defaults(state.groups)
    policy = policies.get((cell.file_idx, cell.sheet, cell.col_key), {})
    if state.column_actions is None:
        # 과거 freetext/skip 호출을 셀 전체 처리로 조용히 바꾸지 않는다.
        policy = {**policy, 'mode': 'partial'}
    return policy

def check_cell(state, db, cell):
    policy = policy_for(state, cell)
    spans = db.active_spans(cell.id)
    result = masking.apply_spans(cell.text, spans, style=state.mask_style)
    mode = policy.get('mode', 'partial')
    # 고정 양식 유지 열: 엔진을 거치지 않고 규칙 검사(regex_soft)만 한다. 경고는 다운로드를 막지 않는다
    soft_keep = mode == 'keep' and policy.get('scan') == 'regex_soft'
    if soft_keep:
        flags, reason = [], ''
    elif mode == 'full':
        complete = len(spans) == 1 and spans[0].start == 0 and spans[0].end == len(cell.text)
        flags = [] if complete else ['full_mask_missing']
        reason = '' if complete else '‘열 전체 가리기’로 정한 열인데 칸 전체가 가려지지 않았습니다. 칸 전체를 가려 주세요.'
    else:
        v = verify.verify_cell(cell.text, result.text, span_count=len(spans), damage_ratio=result.damage_ratio,
                               span_scores=[(s.type, s.score) for s in spans], review_below=review_below_of(db))
        flags, reason = v.flags, v.reason
    if policy.get('required_full') and mode != 'full':
        flags = [*flags, 'excluded_pii']
        reason = '전화번호·주민번호처럼 개인정보가 들어 있는 열인데 ‘그대로 두기’로 되어 있습니다. 열 선택 단계에서 ‘열 전체 가리기’로 바꿔 주세요.'
    if mode == 'keep':
        detail = db.cell_detail(cell.id)
        detected = [s for s in detail['spans'] if s['origin'] == 'model']
        if any(not any(a.start <= s['start'] and a.end >= s['end'] for a in spans) for s in detected):
            flags = [*flags, 'kept_detection']
            reason = '‘그대로 두기’로 한 열인데 개인정보가 발견되었습니다. 해당 부분을 가려 주세요.'
        soft = [s for s in detail['spans'] if s['origin'] == 'regex_soft']
        if any(not any(a.start <= s['start'] and a.end >= s['end'] for a in spans) for s in soft):
            flags = [*flags, 'kept_soft_detection']
            reason = reason or '‘그대로 두기’로 한 열인데 개인정보처럼 보이는 글자가 있습니다. 필요하면 해당 부분을 가려 주세요.'
    # 검토 권장 상태는 필터용이다. 다운로드 허용 여부와는 분리한다.
    # 고정 양식 유지 셀은 경고가 있을 때만 검토 대상으로 둔다.
    # 확인 필요는 시스템이 애매하다고 본 칸(규칙에 걸림, 고유식별정보 낮은 확신도)만이다.
    # 부분 마스킹 열의 모든 칸을 확인 대상으로 세지 않는다 — 전수 확인을 권하면 아무것도 확인되지 않는다.
    # 열 판정이 불확실한 열(policy.uncertain)도 칸마다 확인을 요구하지 않는다. 그건 열 선택 단계의 몫이다.
    required = bool(flags) or verify.needs_priority_review(flags, spans)
    hard = any(f in flags for f in ('residual', 'split_digits', 'full_mask_missing', 'excluded_pii', 'kept_detection'))
    return result, flags, reason, required, hard

def workflow(state, db):
    revision = db.edit_count()
    required = confirmed = blocked = 0
    grid_ack = db.get_meta('grid_ack', {})
    rows = set()
    for cell in db.iter_cells():
        _, _, _, need, hard = check_cell(state, db, cell)
        rows.add((cell.file_idx, cell.sheet, cell.row_no))
        required += int(need)
        acknowledged = db.acknowledged(cell.id)
        grid_key = f'{cell.file_idx}|{cell.sheet}|{cell.col_key}{cell.row_no}'
        if grid_key in grid_ack:
            spans = [dict(s) for s in db.conn.execute('SELECT * FROM span WHERE cell_id=? ORDER BY start, id', (cell.id,))]
            acknowledged = acknowledged or grid_ack[grid_key] == cell_revision(cell.text, spans)
        confirmed += int(need and acknowledged)
        blocked += int(hard)
    validation = db.get_meta('validation', {})
    clean = validation.get('policy_version') == POLICY_VERSION and validation.get('revision') == revision
    built = db.get_meta('output_revision', -1) == revision
    permitted = state.status == 'done' and built and clean and validation.get('status') == 'passed'
    return dict(revision=revision, required=required, confirmed=confirmed, remaining=required-confirmed,
                blocked=blocked, output_current=built, validation_status=validation.get('status', 'pending') if clean else 'pending',
                blockers=validation.get('blockers', []) if clean else [], can_download=bool(permitted),
                processed_rows=len(rows), development=True, policy_version=POLICY_VERSION, review_optional=True)

def validate(state, db):
    current = workflow(state, db)
    blockers = []
    if state.status != 'done': blockers.append('작업이 정상 완료되지 않았습니다.')
    if db.conn.execute('SELECT COUNT(*) FROM cell WHERE processed=0').fetchone()[0]:
        blockers.append('처리하지 않은 셀이 남아 있습니다.')
    if not current['output_current']: blockers.append('최신 검토 수정이 결과 파일에 반영되지 않았습니다.')
    if any(f.status != 'done' or not f.out_path for f in state.files): blockers.append('처리하지 못한 파일이 있습니다.')
    expected, originals = {}, {}
    for cell in db.iter_cells():
        result, flags, reason, required, hard = check_cell(state, db, cell)
        expected[(cell.file_idx, cell.sheet, cell.row_no, cell.col_index)] = result.text
        originals[(cell.file_idx, cell.sheet, cell.row_no, cell.col_index)] = cell.text
        db.update_review(cell.id, flags, reason, result.damage_ratio, required)
    policies = state.column_actions or defaults(state.groups)
    off_sheets = excluded_sheets(state)
    artifacts = [f.out_path for f in state.files if f.out_path]
    if state.combined_path: artifacts.append(state.combined_path)
    if len(state.files) > 1 and not state.combined_path: blockers.append('통합 결과를 생성하지 못했습니다.')
    hashes = {}
    for slot in state.files:
        if not slot.out_path or not slot.out_path.is_file():
            blockers.append('결과 파일이 없습니다.'); continue
        wb = load_workbook(slot.out_path, data_only=False)
        source = load_workbook(slot.path, data_only=False, read_only=True)
        try:
            if wb.sheetnames != source.sheetnames: blockers.append('결과의 시트 구성이 원본과 다릅니다.')
            sheet_plans = {s.sheet: s for s in slot.plan.sheets} if slot.plan else {}
            for ws in wb.worksheets:
                sp = sheet_plans.get(ws.title)
                # '처리하지 않음'으로 둔 시트는 결과 파일에 원본 그대로이고 검사 대상이 아니다.
                # 머리글을 못 찾았다고 파일 전체의 다운로드를 막지 않는다(메모·참고용 작은 시트).
                sheet_excluded = (slot.name, ws.title) in off_sheets
                original_ws = source[ws.title]
                original_values = {(rn, ci): value for rn, row in enumerate(original_ws.iter_rows(values_only=True), 1) for ci, value in enumerate(row, 1)}
                if (ws.max_row, ws.max_column) != (original_ws.max_row, original_ws.max_column): blockers.append('결과의 행·열 구성이 원본과 다릅니다.')
                if not sheet_excluded and (not sp or not sp.header_row):
                    blockers.append(f'‘{ws.title}’ 시트의 머리글 위치를 확인할 수 없습니다. '
                                    '열 선택 화면에서 이 시트를 ‘처리하지 않음’으로 바꿔 주세요.')
                for row in ws.iter_rows():
                    for cell in row:
                        value = cell.value
                        if value is None: continue
                        loc = (slot.idx, ws.title, cell.row, cell.column)
                        if loc in originals and str(original_values.get((cell.row, cell.column))) != originals[loc]:
                            blockers.append('처리 후 업로드 원본이 변경되었습니다. 원본을 다시 업로드해 주세요.')
                        if cell.data_type == 'f' or cell.comment or cell.hyperlink:
                            blockers.append('수식·메모·하이퍼링크가 있어 개인정보 검사를 완료할 수 없습니다.')
                        if loc in expected and str(value) != expected[loc]: blockers.append('선택한 처리 결과와 엑셀의 실제 내용이 일치하지 않습니다.')
                        if sp and cell.row > (sp.header_row or 0):
                            policy = policies.get((slot.idx, ws.title, cell.column_letter))
                            if not policy: blockers.append('분석하지 못한 열에 값이 있습니다.')
            if any(ws._images or ws._charts for ws in wb) or wb.defined_names or wb._external_links:
                blockers.append('그림·차트·정의된 이름·외부 연결은 검사 범위 밖이므로 다운로드를 제한합니다.')
        finally:
            wb.close(); source.close()
    # 통합본도 동일하게 모든 셀의 잔존 형태와 비검사 내용을 확인한다.
    if state.combined_path and state.combined_path.is_file():
        wb = load_workbook(state.combined_path, data_only=False)
        try:
            for ws in wb:
                for row in ws:
                    for cell in row:
                        if cell.value is not None and (cell.data_type == 'f' or cell.comment or cell.hyperlink):
                            blockers.append('통합 엑셀의 최종 검사를 통과하지 못했습니다.')
        finally: wb.close()
    for path in artifacts:
        if path.is_file(): hashes[str(path)] = digest(path)
    report = dict(policy_version=POLICY_VERSION, revision=db.edit_count(),
                  status='failed' if blockers else 'passed', blockers=list(dict.fromkeys(blockers)), hashes=hashes)
    db.set_meta('validation', report)
    return workflow(state, db)

def require_download(state, db):
    info = workflow(state, db)
    if not info['can_download']:
        raise ValueError('현재 수정 사항을 반영한 결과 파일 생성·검증을 완료한 뒤 다운로드할 수 있습니다.')
    hashes = db.get_meta('validation', {}).get('hashes', {})
    paths = [f.out_path for f in state.files if f.out_path]
    if state.combined_path: paths.append(state.combined_path)
    if not paths or any(not p.is_file() or hashes.get(str(p)) != digest(p) for p in paths):
        db.set_meta('validation', {})
        raise ValueError('검증한 결과 파일이 변경되었거나 없습니다. 다시 생성하고 검증해 주세요.')
