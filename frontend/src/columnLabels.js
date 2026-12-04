const COLUMN_NAMES = {
  CVPL_NO: '민원 접수번호', REG_DT: '등록일', RCPT_PATH: '접수 경로',
  PRCS_STTS: '처리 상태', APLCNT_NM: '신청인명', TELNO: '전화번호',
  TEL_NO: '전화번호', SBJT: '민원 제목', QSTN_CN: '민원 내용',
  ANS_CN: '답변 내용', EMAIL_ADDR: '이메일 주소', ADDR: '주소',
}

export function columnName(column) {
  const original = column.header_guess?.trim() || ''
  const key = original.replace(/[\s_-]/g, '').toUpperCase()
  return column.display_name || Object.entries(COLUMN_NAMES).find(([code]) => code.replace(/_/g, '') === key)?.[1] || original || `이름 없는 항목 (${column.col_key})`
}

export function selectionLabel(column, chosen) {
  if (!['full', 'partial', 'keep'].includes(column.recommended_mode)) return '추천 정보 확인 필요'
  if (chosen.mode !== column.recommended_mode || chosen.pii_type !== column.pii_type) return '사용자가 변경함'
  return column.recommended ? '마스킹 추천' : '그대로 유지'
}
