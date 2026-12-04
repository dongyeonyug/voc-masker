# Figma 기반 프론트엔드 개편

> 2026-10-16: 현재 기본 검토 단계는 카드 목록이 아닌 엑셀형 표로 교체했습니다.
> 실제 실행 경로, API 연결, 검증 결과와 남은 브라우저 검증 항목은 [SPREADSHEET_REVIEW.md](SPREADSHEET_REVIEW.md)를 따릅니다.
> 아래는 과거 개편 당시의 기록입니다.

> 아래는 이전 3단계 화면 개편 기록입니다. 현재 승인된 5단계 컬럼 선택 흐름과 서버 검증 정책은 [COLUMN_WORKFLOW.md](COLUMN_WORKFLOW.md)를 따릅니다.

## 적용 기준과 업무 흐름

참조 디자인: https://www.figma.com/design/Hz7vla9g2dVasL37h13BU9?node-id=0-1

Figma MCP로 업로드(1:2), 처리 진행(1:28), 처리 완료(1:60), 파일 처리 실패(3:2), 개인정보 검증 실패(3:46)의 코드·디자인 정보와 스크린샷을 확인했다.

흰색 88px 헤더, 910px 중앙 카드, 18px 카드 모서리, 배경 `#f5f8fc`, 주요 색상 `#1467bc`, 본문 색상 `#102a43`, 오류 배경 `#fdedeb`를 적용했다. 실제 기능을 담기 위해 카드 높이는 고정하지 않는다. 디자인의 Noto Sans KR은 로컬 설치된 경우 사용하며, 없으면 맑은 고딕 등 시스템 글꼴로 대체한다. 외부 폰트·CDN·UI 라이브러리를 추가하지 않았다. 참조 화면에는 다운로드할 이미지/SVG 자산이 없었으며 아이콘은 디자인처럼 문자와 도형으로 구성했다.

| 사용자에게 보이는 단계 | 유지한 기존 업무 |
| --- | --- |
| 파일 업로드 | 다중 파일 선택·드롭 → 열 판정 확인 → 양식 단위 처리/제외 변경 |
| 처리 진행 | 실제 SSE → 연결 실패 시 순차 폴링 → 중단/재개 |
| 결과 다운로드 | 산출물 확인 ↔ 개인정보 검수 → 수정 반영 재생성 → 개별/통합 Excel·ZIP |

발생 상황·요인 분류, 증가·반복 민원 알림, 명절 예측은 구현하지 않았고 화면에 표시하지 않는다.

## 파일 구성

- `frontend/src/App.jsx`: API 호출, 계획/작업 상태, 화면 전환, SSE/폴링, 중복 요청 방지, 미반영 검수 수정 상태.
- `frontend/src/components/WorkflowLayout.jsx`: Header(데이터 관리, 아이콘만 있는 **프로그램 종료** 버튼 — `title`/`aria-label` 이 "프로그램 종료"), ShutdownDialog(확인 → 처리 중이면 409 확인 → 종료 안내 화면), StepIndicator, StatusIcon, ErrorPage.
- `frontend/src/components/UploadPage.jsx`: 다중 XLSX/XLSM 파일 선택·드롭·제외, 표시 방식 설정.
- `frontend/src/components/ColumnCheckPage.jsx`: 처리 대상 우선 표시, 제외 열 조정, 정형 개인정보 경고, 통계 접기.
- `frontend/src/components/JobPage.jsx`: 진행/결과 화면, 단계·경과 시간, 파일별 실패, 다운로드 표시 정책.
- `frontend/src/components/RetainedData.jsx`: 기존 보관 현황 및 삭제 기능 분리.
- `frontend/src/Review.jsx`: 기존 검수 조작 유지, 열 필터 접기, 미반영 수정 안내, 키보드 하이라이트 조작, 100행 이후 페이지 로딩 보완, 이전 목록 요청이 최신 선택을 덮는 문제 방지.
- `frontend/src/jobPresentation.js`: 표시 정책 및 시간/단계 해석.
- `frontend/src/styles.css`: Figma 스타일, 반응형 레이아웃, 키보드 포커스, 동작 줄이기 설정.
- `frontend/tests/`: 표시 정책 검사와 실제 HTTP 회귀 검사.

백엔드 소스와 `frontend/src/api.js`는 수정하지 않았다. 런타임 요청은 기존 상대 경로의 로컬 API만 사용한다.

## 검증/다운로드 정책과 추가 과제

현재 API의 `status=done`은 작업 실행 완료이며 개인정보 검증 통과·사람 검수 완료를 뜻하지 않는다. `must_review`는 추가 확인 대상의 수이고, 0이어도 검증 통과를 증명하지 않는다. 이 UI는 어떤 경우에도 검토 요망 0건을 검증 성공으로 표시하지 않는다.

완료 작업의 산출물이 존재하고 검수 요약을 성공적으로 조회했으며 검토 요망이 0건이고 미반영 수정이 없을 때 기존 다운로드 기능을 제공한다. 이때도 검증 통과 여부 미확인 안내를 표시한다. 검토 요망이 있거나 검수 상태 조회 실패/대기, 미반영 수정, 처리 실패/중단인 경우 화면의 다운로드 링크를 숨긴다. 파일 저장이 전부 실패하면 실패 카드로 전환하며 일부 실패면 파일별 오류를 표시한다.

추가 작업이 필요한 백엔드 항목:

1. 명시적인 자동 검증 결과와 사람 검수 완료 상태/기록을 API에 제공해야 한다.
2. **현재 다운로드 API는 검증 상태를 확인하지 않는다. 직접 API 접근은 이 UI 제한을 우회할 수 있다.** 서버 측 차단은 이번 프론트엔드 작업으로 완료되지 않았다.
3. `rebuild`는 결과 파일과 작업 집계는 다시 만들지만 검수 요약 DB의 경고 상태를 다시 계산하지 않는다. 따라서 수정 후에도 `must_review`가 남아 화면 다운로드 제한이 유지될 수 있다. 재검사 결과/경고 갱신과 승인 흐름을 서버에 추가해야 한다. UI에서 임의로 경고를 지우지 않는다.
4. 사람 검수 완료 버튼은 기록 API가 없어 추가하지 않았다. 새로고침 후 작업 복구와 미반영 수정의 서버 영속 상태도 기존 API 밖의 과제다.

예상 시간은 서버 `eta`가 유효하고 마스킹 처리 칸이 20개 이상인 첫 실행에서만 제공하며, 파일 생성 시간을 제외한 마스킹 예상 시간이라고 표시한다. 중단 후 재개는 정지 시간이 서버 계산에 섞일 수 있어 예상 시간을 숨긴다.

## 수행한 검증

- `npm run build` 통과.
- `node --test tests/jobPresentation.test.mjs`: 4개 검사 통과. 실패/중단, 검수 조회 오류, 추가 검토, 미반영 수정, 산출물 부재, 진행률 100%와 완료 구분.
- `run_api_regression.py`: 운영 데이터와 분리한 임시 폴더에 합성 Excel과 테스트용 지연 정규식 엔진을 만들고 실제 로컬 FastAPI 서버를 구동해 기존 `api.js`를 호출했다. 다중 XLSX/XLSM 업로드, 양식 묶음, 열 변경 반영, SSE, 수동 추가/해제/복원/유형 변경, 재생성, 개별·통합 Excel 및 ZIP 다운로드, 손상 파일/미지원 형식, 실제 검토 요망 응답, 중단/재개를 확인했다. 다운로드한 Excel의 실제 수정 내용과 제외 열 원본 유지, ZIP 구성을 검사했다. 테스트 서버와 임시 데이터는 종료 시 정리한다.
- 기존 `backend`의 `python -m tests.test_m3`: 전체 통과.
- `git diff --check` 통과. 백엔드와 `api.js` 변경 없음 확인. 프론트엔드 소스에서 외부 URL/CDN 참조 없음 확인.

**미검증**: 연결 가능한 테스트 브라우저가 없어 실제 브라우저에서 픽셀 비교, 반응형 화면, 키보드 이동, 파일 선택/드래그, SSE 연결 실패 시 UI 폴백을 자동 조작하지 못했다. Figma 일치도를 시각 검증 완료로 보고하지 않는다. 실제 운영 모델과 실제 민원 파일, VBA가 있는 XLSM 보존, 네트워크를 물리적으로 끊은 실행은 이번 검사 범위에 포함하지 않았다. HTTP 회귀 검사는 UI 클릭 회귀 검사를 대체하지 않는다.

## Windows PowerShell 실행

프론트엔드 개발 서버:

```powershell
cd C:\develop\VOCPLject\frontend
npm run dev
```

다른 터미널에서 백엔드:

```powershell
cd C:\develop\VOCPLject\backend
.\.venv\Scripts\python.exe -m app.main --no-browser
```

개발 화면은 `http://localhost:5173`에서 연다. 의존성이 이미 설치된 현재 환경은 추가 설치가 필요 없다.

빌드 및 검사:

```powershell
cd C:\develop\VOCPLject\frontend
npm run build
node --test tests/jobPresentation.test.mjs
cd C:\develop\VOCPLject
$env:PYTHONIOENCODING='utf-8'
.\backend\.venv\Scripts\python.exe frontend\tests\run_api_regression.py
```

빌드 후 `http://127.0.0.1:8777`에서도 백엔드가 배포 화면을 제공한다. 서버 실행 시 해당 포트가 이미 사용 중이면 콘솔에 출력된 주소를 따른다.
