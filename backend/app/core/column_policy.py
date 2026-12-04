"""기존 내용 기반 판정에 덧붙이는 컬럼별 처리 정책. 추천은 안전 보증이 아니다."""
import re
from .. import config
from ..engines.base import USER_TYPES

ALIASES = {
    'name': {'신청인명', '신청인', '성명', '이름', 'aplcnt_nm', '민원인명'},
    'phone': {'전화번호', '연락처', '휴대전화', '휴대폰', 'telno', 'tel_no', 'phone'},
    'email': {'이메일', '이메일주소', 'email', 'email_addr'},
    'rrn': {'주민등록번호', '주민번호', 'rrn'},
    'address': {'주소', '신청인주소', 'addr', 'address'},
}
TEXT_HEADERS = {'민원제목', '제목', '민원내용', '본문', '내용', 'sbjt', 'qstn_cn',
                '민원건명', '건명', '타이틀', '문의제목', '상담제목', '민원본문', '문의내용', '상담내용', '질의내용', '요청내용',
                'title', 'subject', 'content', 'contents', 'context', 'body', 'question'}
#: 답변 열은 기본으로 유지를 추천한다(U2). 사용자가 부분 마스킹으로 바꿀 수 있다
ANSWER_HEADERS = {'답변', '답변내용', '회신', '회신내용', '응답', 'ans_cn', 'answer', 'reply'}
BUSINESS_HEADERS = {'접수일', '등록일', '처리상태', '접수경로', '민원접수번호', 'reg_dt', 'rcpt_path', 'prcs_stts', 'cvpl_no'}

DISPLAY_NAMES = {
    'CVPL_NO': '민원 접수번호', 'REG_DT': '등록일', 'RCPT_PATH': '접수 경로',
    'PRCS_STTS': '처리 상태', 'APLCNT_NM': '신청인명', 'TELNO': '전화번호',
    'TEL_NO': '전화번호', 'SBJT': '민원 제목', 'QSTN_CN': '민원 내용',
    'ANS_CN': '답변 내용', 'EMAIL_ADDR': '이메일 주소', 'ADDR': '주소',
}

def display_name(header):
    key = normalized(header)
    return next((name for code, name in DISPLAY_NAMES.items() if normalized(code) == key), str(header or ''))

def normalized(value):
    return re.sub(r'[\s_\-]', '', str(value or '')).lower()

def fixed_form_roles(group):
    """고정 양식이면 {col_key: 'title'|'question'}, 꺼져 있거나 제목·질문 중 하나라도 없으면 None."""
    if not config.fixed_form_enabled():
        return None
    roles = {}
    for col in group.columns:
        header = normalized(col.header_guess)
        for role, names in config.FIXED_FORM.items():
            if header in {normalized(n) for n in names}:
                roles[col.col_key] = role
    return roles if set(roles.values()) == {'title', 'question'} else None

def form_mismatch(group):
    return config.fixed_form_enabled() and fixed_form_roles(group) is None

def recommendation(col, roles=None):
    """roles 가 있으면 고정 양식 정책(제목·질문만 부분, 나머지 유지)을 쓴다."""
    header = normalized(col.header_guess)
    typ = col.structured_pii
    for code, names in ALIASES.items():
        if header in {normalized(n) for n in names}:
            typ = code
            break
    uncertain = 'insufficient_sample' in col.flags or 'ambiguous' in col.flags or not col.header_guess
    scan = 'engine'
    if typ:
        mode, reason = 'full', '개인정보를 직접 담는 열로 추정되어 전체 마스킹을 추천합니다.'
    elif roles is not None and col.col_key in roles:
        mode, reason = 'partial', '문장에 포함된 개인정보만 가리는 방식을 추천합니다.'
    elif roles is not None:
        mode, reason, uncertain, scan = 'keep', '고정 양식의 업무 열로 원본 유지를 추천합니다. 규칙 기반 검사 결과는 경고로만 표시합니다.', False, 'regex_soft'
    elif header not in {normalized(n) for n in ANSWER_HEADERS} and (
            header in {normalized(n) for n in TEXT_HEADERS} or col.verdict == 'freetext'):
        mode, reason = 'partial', '문장에 포함된 개인정보만 가리는 방식을 추천합니다.'
    else:
        mode, reason = 'keep', '업무 값 유지 후보입니다. 개인정보 포함 여부는 추가로 검사합니다.'
        uncertain = uncertain or header not in {normalized(n) for n in BUSINESS_HEADERS}
    return dict(recommended_mode=mode, pii_type=typ or 'name', recommended=mode != 'keep',
                required_full=bool(typ), uncertain=uncertain, recommendation_reason=reason,
                display_name=display_name(col.header_guess), scan=scan)

def group_recommendations(group):
    roles = fixed_form_roles(group)
    return {col.col_key: recommendation(col, roles) for col in group.columns}

def defaults(groups):
    out = {}
    for group in groups:
        recs = group_recommendations(group)
        for col in group.columns:
            policy = recs[col.col_key]
            for member in group.members:
                out[(member.file_idx, member.sheet, col.col_key)] = {
                    **policy, 'mode': policy['recommended_mode'], 'source': 'recommended',
                }
    return out

def resolve(groups, actions):
    """mode 'exclude' = 그 열을 읽지도 검사하지도 않는다(시트 제외). 결과 파일에는 원본 그대로 남는다."""
    if not isinstance(actions, list):
        raise ValueError('열 선택값은 목록이어야 합니다.')
    by_group = {g.gid: g for g in groups}
    out, seen = defaults(groups), set()
    for item in actions:
        if not isinstance(item, dict):
            raise ValueError('열 선택값 형식이 올바르지 않습니다.')
        gid, key, mode = item.get('group'), item.get('col_key'), item.get('mode')
        group = by_group.get(gid)
        if not group or key not in {c.col_key for c in group.columns}:
            raise ValueError('존재하지 않는 양식 또는 열입니다. 파일을 다시 분석해 주세요.')
        members = group.members
        if 'file_idx' in item or 'sheet' in item:
            if type(item.get('file_idx')) is not int or not isinstance(item.get('sheet'), str):
                raise ValueError('파일 번호와 시트 이름을 함께 지정해 주세요.')
            members = [m for m in members if m.file_idx == item['file_idx'] and m.sheet == item['sheet']]
            if not members:
                raise ValueError('해당 양식에 속하지 않는 파일 또는 시트입니다.')
        targets = [(m.file_idx, m.sheet, key) for m in members]
        if any(target in seen for target in targets):
            raise ValueError('동일한 열 선택값이 중복되었습니다.')
        seen.update(targets)
        if mode not in ('full', 'partial', 'keep', 'exclude'):
            raise ValueError('처리 방식은 전체 마스킹, 부분 마스킹, 유지, 시트 제외 중 하나여야 합니다.')
        typ = item.get('pii_type') or out[(group.members[0].file_idx, group.members[0].sheet, key)]['pii_type']
        if typ not in USER_TYPES:
            raise ValueError('알 수 없는 개인정보 유형입니다.')
        for member in members:
            policy = out[(member.file_idx, member.sheet, key)]
            if policy['required_full'] and mode == 'partial':
                raise ValueError('정형 개인정보 열은 전체 마스킹 또는 위험 경고가 있는 유지 방식만 선택할 수 있습니다.')
            policy.update(mode=mode, pii_type=typ,
                          source='recommended' if mode == policy['recommended_mode'] and typ == policy['pii_type'] else 'user')
    return out
