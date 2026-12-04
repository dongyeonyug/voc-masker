# 오프라인 구동

설치 대상 PC 에는 인터넷이 없습니다. 이 문서는 **그래도 돌아간다는 것을 어떻게
보장하고 어떻게 확인하는지**를 적습니다.

---

## 왜 어려운가

코드에 `requests.get(...)` 을 안 쓰는 것만으로는 부족합니다. 네트워크 호출은 보통
**라이브러리 안에 숨어 있습니다.**

| 숨는 곳 | 증상 |
|---|---|
| 모델 라이브러리가 저장소를 조회 | 첫 실행이 수십 초 멈춤 |
| 화면이 외부 폰트·CDN 을 불러옴 | 글꼴이 깨지고 화면이 늦게 뜸 |
| `pip install` 이 인터넷을 봄 | 설치 자체가 불가 |
| 분석·텔레메트리 스크립트 | 사내 보안 정책 위반 |

그래서 **눈으로 찾지 않고 도구로 찾고, 랜선을 뽑고 확인합니다.**

---

## 확인하는 방법

```bash
python installer/offline_audit.py          # 정적 점검만 (몇 초)
python installer/offline_audit.py --run    # 네트워크를 끊고 전 구간 실행
```

### 무엇을 보는가

**① 실제로 가져오는 자리만 실패로 센다**

"외부 주소가 보이는가"로 세면 못 씁니다. React 번들에는
`http://www.w3.org/2000/svg` 같은 **XML 네임스페이스 식별자**가 들어 있고, 이건
네트워크로 가져오는 주소가 아닙니다. 그래서 가져오는 자리만 봅니다.

```
fetch("https://…")        <script src="https://…">    <link href="https://…">
@import url(https://…)    url(https://…)              new EventSource("https://…")
importScripts(…)          navigator.sendBeacon        axios.get("https://…")
```

그 외의 외부 주소는 **참고로만** 띄웁니다 — 가려지지 않고 눈에 보이되, 실패로는
세지 않습니다.

**② 오프라인 안전장치**

- `HF_HUB_OFFLINE` · `TRANSFORMERS_OFFLINE` 가 켜져 있는지 (`backend/run.py`)
- 서버가 `127.0.0.1` 에만 바인딩하는지

**③ 폰트**

외부 폰트를 하나도 불러오지 않습니다. 아래 "폰트" 항목 참고.

**④ 네트워크를 끊고 전 구간 실행**

리눅스·macOS 에서는 네트워크 네임스페이스를 분리해(`unshare -rn`) 외부를 완전히
막고 돌립니다. 그 안에서 모듈 적재 → 엔진 등록 → 엑셀 처리 → 검수 → 산출물 →
서버 기동·화면까지 확인합니다.

> **주의** — `unshare -rn` 은 외부를 막는 동시에 **루프백(lo)까지 내려버립니다.**
> 실제 사내망 PC 는 외부만 막히고 루프백은 살아 있으므로, 검사 스크립트가
> `lo` 를 다시 올립니다. 이걸 안 하면 "서버에 접속 불가"가 나는데 제품 문제가
> 아니라 검사 환경 문제입니다.

### 현재 결과

```
정적 점검       파일 35개 · 가져오는 외부 호출 0건
안전장치        HF_HUB_OFFLINE ✓  TRANSFORMERS_OFFLINE ✓  127.0.0.1 바인딩 ✓
폰트            외부 폰트 참조 0건
네트워크 차단 실행
  외부 차단 확인 ✓
  모듈 적재          0.41초
  엔진 등록·준비      0.00초
  엑셀 처리          0.24초   70칸 · 탐지 84
  검수·수정 반영      0.05초
  서버 기동·화면      0.65초   api 200 · ui 200
  전 구간           1.4초
```

---

## 의존성 설치 (오프라인)

휠을 미리 받아 `backend/wheels/win_amd64/` 에 넣어두었습니다 (약 9MB, 23개).

```bat
cd backend
py -m venv .venv
.venv\Scripts\activate
pip install --no-index --find-links wheels\win_amd64 -r requirements-build.txt
```

`--no-index` 가 핵심입니다. 빼면 pip 이 인터넷을 보려다 멈춥니다.

`installer\build_windows.bat` 은 `wheels\win_amd64` 가 있으면 **자동으로 오프라인
설치 경로를 씁니다.**

버전은 `requirements.txt` 에 고정했습니다. **버전을 바꾸면 휠도 다시 받아야
합니다.** 받는 방법은 `backend/wheels/README.md` 에 있습니다.

---

## 폰트 — 번들하지 않기로 했다

원래 계획은 Noto Sans KR 을 로컬 번들로 넣는 것이었습니다. **넣지 않기로
바꿨습니다.**

| | |
|---|---|
| 이유 | 설치 대상 OS 에 한글 폰트가 이미 있다 (윈도우 Malgun Gothic · macOS Apple SD Gothic Neo) |
| 비용 | Noto Sans KR 은 굵기 하나가 4~5MB. 두 굵기만 넣어도 10MB 가까이 늘어난다 |
| 얻는 것 | PC 간 글꼴 모양이 똑같아진다 — 사내 도구에서 그 값이 크지 않다 |

중요한 건 **폰트를 번들하는 것이 아니라 폰트를 가져오지 않는 것**입니다.
구글 폰트 CDN 을 한 줄 불러오면 사내망에서 화면이 수십 초 멈춥니다. 그래서
CSS 는 OS 기본 폰트만 지정하고, 감사 스크립트가 외부 폰트 참조를 매번 확인합니다.

```css
font-family: 'Apple SD Gothic Neo', 'Malgun Gothic', system-ui, -apple-system, sans-serif;
```

나중에 글꼴 통일이 필요해지면, 전체 폰트를 넣지 말고 **자주 쓰는 한글 음절로
부분집합(subset)** 을 만들어 1MB 내로 넣는 쪽을 권합니다.

---

## 엔진(모델)과 오프라인

엔진은 설치 후 `models/` 폴더에 넣습니다. 엔진이 네트워크를 쓰면 이 모든 노력이
무의미해지므로, 규격 문서(`docs/ENGINE_SPEC.md`)에 **네트워크 호출 금지**를
명시했습니다.

`backend/run.py` 가 시작할 때 아래를 켭니다. 모델 라이브러리가 조용히 저장소를
조회하는 것을 막는 가장 흔한 조치입니다.

```python
HF_HUB_OFFLINE=1
TRANSFORMERS_OFFLINE=1
HF_HUB_DISABLE_TELEMETRY=1
```

엔진을 받으면 **그 엔진을 넣은 상태로 `offline_audit.py --run` 을 다시
돌려야 합니다.** 지금 통과한 것은 내장 더미 엔진 기준입니다.

---

## 데이터 폴더와 네트워크 드라이브

데이터 폴더가 공유 드라이브(SMB·NFS)면 **SQLite 파일 잠금이 깨져 DB가
손상됩니다.** 프로그램이 시작할 때 경로를 검사해 거르고 화면에 경고를 띄웁니다.

```
%LOCALAPPDATA%\voc-masker        ← 기본값 (로컬 디스크)
\\서버\공유\VOC\                  ← 거부
```

바꾸려면 `VOCMASK_DATA_DIR` 환경변수를 쓰고, 반드시 로컬 디스크를 지정합니다.

---

## 배포 전 점검표

```
[ ] python installer/offline_audit.py --run       → 실패 0건
[ ] 엔진을 넣은 상태로 한 번 더                      → 실패 0건
[ ] installer\build_windows.bat                   → 번들 생성
[ ] iscc installer\setup.iss                      → 설치파일 생성
[ ] 인터넷이 없는 윈도우 PC 에서 설치 → 실행 → 엑셀 1건 처리
[ ] 첫 실행이 3초 안에 화면이 뜨는지                  → 넘으면 네트워크 조회 의심
[ ] 백신·SmartScreen 이 막지 않는지                  → 막히면 담당 부서 협의
[ ] 데이터 폴더가 로컬 디스크인지
```

마지막 두 줄은 **코드로 해결되지 않습니다.** 담당자 확인이 필요합니다.
