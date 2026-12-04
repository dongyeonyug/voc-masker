"""테스트용 '지저분한' 민원 엑셀을 만든다.

실제 공공기관 엑셀에서 흔한 것들을 일부러 넣었다.
 - 1행이 보고서 제목, 2행 공백, 3행이 실제 머리글
 - 열 이름이 DB 약어 (QSTN_CN 등)
 - 등록일자는 날짜 타입, 민원번호는 문자열
 - 신청인명·연락처가 별도 열 (처리 대상이 아니지만 경고 대상)
 - 본문에 개인정보가 섞여 있고 대표번호·열차번호도 같이 있음

여기 쓰인 개인정보는 전부 실존 불가능한 가짜다.
"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

from openpyxl import Workbook

ROWS = [
    (
        "2026-0412", date(2026, 4, 12), "홈페이지", "김도윤", "010-0447-2918",
        "환불 위약금 과다 부과 관련 확인 요청",
        "안녕하세요. 지난 9월 29일 부산역에서 서울행 KTX를 이용하려다 취소했습니다. "
        "승차권번호는 85512-1043-27781-16 이고 좌석은 3호차 7A석 이었습니다. "
        "결제는 신한카드 5412 7700 1234 5671 로 했습니다. "
        "환불은 국민은행 999-4471-2208-31 로 받고 싶습니다. "
        "연락처 010-0447-2918 / 이메일 dy.kim.voc@naver.com 으로 답변 주세요. "
        "고객센터 1544-7788 은 계속 통화중이네요.",
    ),
    (
        "2026-0455", date(2026, 4, 15), "앱", "박서윤", "010-0712-6650",
        "승차권 명의변경 문의드립니다",
        "주민번호는 780620-1000007 입니다. 여권번호 M99412765 도 같이 확인 부탁드립니다. "
        "운전면허번호 99-12-345678-21 로도 신분 확인이 되나요. "
        "비밀번호는 Korail@1234 로 가입했습니다.",
    ),
    (
        "2026-0501", date(2026, 4, 18), "전화", "정하은", "019-553-8841",
        "KTX 101 객실 온도 조절 요청",
        "10월 2일 서울역 08시 30분 출발 KTX 101 열차를 이용했습니다. "
        "객실 온도가 너무 낮았습니다. 대전역 정차 시 2분 지연이 있었고 "
        "종착역 도착은 11시 12분이었습니다. 운임 23,700원 을 생각하면 개선이 필요합니다. "
        "고객센터 1544-7788 로 세 번 전화했는데 연결이 안 됩니다.",
    ),
    (
        "2026-0523", date(2026, 4, 20), "홈페이지", "최지훈", "010-0335-7719",
        "특정 열차 좌석 민원 처리 결과 문의",
        "10월 4일 동대구에서 18시 05분에 출발한 KTX 특실에 앉았던 사람입니다. "
        "그때 말씀드린 테이블 파손 건이 어떻게 처리됐는지 알고 싶습니다.",
    ),
    (
        "2026-0544", date(2026, 4, 22), "방문", "한소영", "016-221-9043",
        "장애인 할인 적용 안됨 및 역 주차장 개선 요청",
        "저는 시각장애가 있어서 동반인 1명과 같이 탑니다. 창구에서 거절당했습니다. "
        "장애인등록증 번호는 2024-1100-3300-4411 입니다. "
        "천안아산역에 제 차(12쥐3480) 를 세웠는데 장애인 구역이 두 칸뿐입니다.",
    ),
]


def build(path: Path) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "접수현황"

    ws["A1"] = "2026년 4월 고객의소리 접수현황"
    # 2행은 비워 둔다
    headers = ["CVPL_NO", "REG_DT", "RCPT_PATH", "APLCNT_NM", "TELNO", "SBJT", "QSTN_CN"]
    for i, h in enumerate(headers, start=1):
        ws.cell(row=3, column=i).value = h

    for r, row in enumerate(ROWS, start=4):
        for c, value in enumerate(row, start=1):
            ws.cell(row=r, column=c).value = value

    # 표본을 늘린다. 신청인명·연락처는 실제처럼 매 행 다른 값으로 둔다
    # (분류 열과 달리 사람 정보 열은 값이 거의 다 다르다)
    SUR = "김이박최정강조윤장임한오서신권황안송류홍"
    GIVEN = ["도윤", "서윤", "하은", "지훈", "소영", "민준", "지우", "현우", "예린", "성민"]
    r = 4 + len(ROWS)
    seq = 0
    for rep in range(6):
        for row in ROWS:
            for c, value in enumerate(row, start=1):
                v = value
                if c == 1 and isinstance(value, str):
                    v = f"{value}-{rep}"
                elif c == 4:  # 신청인명
                    v = SUR[seq % len(SUR)] + GIVEN[seq % len(GIVEN)]
                elif c == 5:  # 연락처
                    v = f"010-0{(seq * 137) % 900 + 100}-{(seq * 491) % 9000 + 1000}"
                ws.cell(row=r, column=c).value = v
            seq += 1
            r += 1

    ws2 = wb.create_sheet("통계")
    ws2["A1"] = "접수경로"
    ws2["B1"] = "건수"
    ws2["A2"], ws2["B2"] = "홈페이지", 18
    ws2["A3"], ws2["B3"] = "앱", 7

    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


if __name__ == "__main__":
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "sample_voc.xlsx")
    print(build(out))
