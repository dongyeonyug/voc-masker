# 엔진 어댑터 규격 (ENGINE_SPEC)

버전 1.0 · 2026-10-12

이 문서는 **마스킹 모델을 시스템에 붙이는 규격**입니다.
모델을 어떤 방식으로 만들었는지(파인튜닝 BERT, LLM, 규칙, 혼합)는 상관없습니다.
아래 인터페이스만 맞추면 시스템이 그대로 사용합니다.

---

## 1. 한 줄 요약

> **문자열 목록을 받아, 개인정보가 있는 위치 목록을 돌려준다.**

시스템은 모델 내부를 전혀 모릅니다. 토크나이저도, 청크 분할도, 후처리도 엔진 책임입니다.

---

## 2. 인터페이스

```python
from app.engines.base import MaskingEngine, Span

class MyEngine(MaskingEngine):
    name = "v4-홍길동"          # 화면과 처리 기록에 표시됨. 유일해야 함
    version = "1.0.0"
    types = ("name", "phone", ...)   # 이 엔진이 탐지할 수 있는 유형

    def warmup(self) -> None:
        """모델을 메모리에 올린다. 시스템이 시작할 때 한 번 호출한다."""

    def detect(self, texts: list[str]) -> list[list[Span]]:
        """texts와 같은 길이의 리스트를 돌려준다.
        i번째 원소는 texts[i]에서 찾은 Span 목록."""
```

### Span

```python
@dataclass(frozen=True)
class Span:
    start: int      # 문자 인덱스 (포함)
    end: int        # 문자 인덱스 (제외)
    type: str       # 아래 3장의 유형 코드
    score: float    # 0.0 ~ 1.0 확신도
```

`text[span.start:span.end]` 가 가려야 할 값과 **정확히 일치**해야 합니다.

---

## 3. 유형 코드 (18종)

| 코드 | 이름 | 코드 | 이름 |
|---|---|---|---|
| `name` | 이름 | `birth` | 생년월일 |
| `phone` | 전화번호 | `member_no` | 회원번호 |
| `email` | 이메일 | `user_id` | 아이디 |
| `address` | 주소 | `password` | 비밀번호 |
| `rrn` | 주민등록번호 | `passport_no` | 여권번호 |
| `card_no` | 카드번호 | `foreign_reg_no` | 외국인등록번호 |
| `account_no` | 계좌번호 | `driver_lic_no` | 운전면허번호 |
| `ticket_no` | 승차권번호 | `car_no` | 차량번호 |
| `seat_no` | 좌석번호 | `disability_no` | 장애인등록증번호 |

기준은 한국철도공사 개인정보처리방침의 수집 항목과 개인정보 보호법 제23·24조입니다.

### 가리면 안 되는 것

아래를 Span으로 내놓으면 **감점**입니다. 민원 내용 자체이기 때문입니다.

- 기관 대표번호 — `1544-7788`, `1588-7788`
- 열차번호 — `KTX 101`, `무궁화 1207`
- 금액, 날짜, 시각, 지연 시간
- 역 이름, 우편번호, 민원접수번호
- 장애·건강을 **서술한 문장** — `시각장애가 있는 어머니를 모시고`
  장애인등록증 **번호**만 `disability_no`로 가립니다

`types`에 선언하지 않은 유형의 Span은 시스템이 **무시**합니다.

---

## 4. 지켜야 할 규칙

### 좌표

- 입력받은 문자열 기준 **문자 인덱스**입니다. 바이트나 토큰 인덱스가 아닙니다
- `0 <= start < end <= len(text)`
- 범위를 벗어난 Span은 시스템이 버리고 경고 로그를 남깁니다

### 겹침

- 겹치는 Span을 내놓아도 됩니다. 시스템이 **긴 것을 남기고 정리**합니다
- 다만 같은 구간에 다른 유형을 여러 개 내놓으면 어느 것이 선택될지 보장하지 않습니다

### 입력

- `texts`에는 **빈 문자열이 들어올 수 있습니다.** 빈 리스트를 돌려주세요
- 길이가 수천 자인 문자열이 들어올 수 있습니다. 모델 입력 길이 제한은 **엔진이 알아서** 나눠 처리하세요
- 시스템은 보통 **8~32개씩 묶어** 호출합니다. 배치 처리를 구현하면 그만큼 빨라집니다

### 출력

- **반드시 `len(texts)`와 같은 길이**를 돌려주세요. 하나라도 어긋나면 작업이 실패합니다
- 순서를 유지하세요
- 못 찾았으면 빈 리스트 `[]`를 넣으세요. `None`은 안 됩니다

### 금지

- **네트워크 호출 금지.** 오프라인 사내망에서 구동됩니다. 모델 자동 다운로드, API 호출, 외부 조회 전부 불가
- **표준 출력 오염 금지.** `print` 대신 `logging`을 쓰세요
- **전역 상태 변경 금지.** 작업 디렉터리 변경, 환경변수 덮어쓰기 등

---

## 5. 모델 폴더 구조

`models/` 아래에 폴더 하나로 넣으면 시스템이 자동 인식합니다.

```
models/
└─ v4-홍길동/
   ├─ engine.json        필수 — 메타 정보
   ├─ adapter.py         custom일 때만
   └─ (모델 파일들)
```

### engine.json

```json
{
  "name": "v4-홍길동",
  "version": "1.0.0",
  "adapter": "bert_token_cls",
  "types": ["name", "phone", "email", "address", "rrn", "card_no",
            "account_no", "ticket_no", "seat_no", "birth", "member_no",
            "user_id", "password", "passport_no", "foreign_reg_no",
            "driver_lic_no", "car_no", "disability_no"],
  "params": {
    "max_len": 300,
    "chunk": 200,
    "overlap": 50,
    "batch_size": 16
  },
  "notes": "학습 데이터 2,500건 + 한글 표기 전화번호 추가"
}
```

### adapter 값

| 값 | 설명 |
|---|---|
| `bert_token_cls` | HuggingFace `AutoModelForTokenClassification` + BIO 라벨. **현재 v3가 이 형태** |
| `regex_only` | 정규식만 (개발·폴백용) |
| `custom` | 같은 폴더의 `adapter.py`에서 `Engine` 클래스를 불러옴 |

`bert_token_cls`를 쓰면 **코드를 한 줄도 안 써도 됩니다.** 모델 폴더와 `engine.json`만 넣으면 됩니다.

### custom일 때 adapter.py

```python
from app.engines.base import MaskingEngine, Span

class Engine(MaskingEngine):
    def __init__(self, model_dir: str, params: dict):
        self.model_dir = model_dir
        ...

    def warmup(self): ...
    def detect(self, texts): ...
```

클래스 이름은 반드시 `Engine`이어야 합니다.

---

## 6. 넘겨줄 때 같이 보내주세요

| 항목 | 이유 |
|---|---|
| 모델 폴더 (`engine.json` 포함) | 등록용 |
| 학습에 쓴 데이터 건수와 구성 | 처리 기록에 남김 |
| 알고 있는 약점 | 검수 필터 조정에 사용 |

**평가셋을 학습에 넣지 마세요.** `eval/eval_input.jsonl` 784건은 채점 전용입니다.
넣으면 점수가 올라가지만 실제 성능과 무관해집니다.

---

## 7. 성능 기준

재현율만이 아니라 **속도와 용량도 평가 항목**입니다.

| 항목 | 기준 |
|---|---|
| 재현율 | 높을수록 좋음. 현재 기준선 95.2% |
| 고유식별정보 재현율 | 주민·여권·외국인·면허·장애인·카드·계좌는 **100% 유지** |
| 무오염 문서 오탐률 | 낮을수록 좋음. 현재 32% (개선 필요) |
| **건당 처리 시간** | **CPU 단독 기준.** 현재 729ms |
| **모델 용량** | 작을수록 좋음. 설치파일 크기에 직결됨 |

재현율이 0.5%p 오르고 속도가 2배 느려지면 **채택하지 않을 수 있습니다.**
설치 용량과 처리 시간이 실사용에 직접 영향을 주기 때문입니다.

---

## 8. 등록 확인 방법

모델 폴더를 넣고 시스템을 켜면:

1. 시작 화면의 엔진 목록에 나타납니다
2. `engine.json`이 잘못되면 **이유와 함께 오류**가 표시됩니다
3. 평가셋 자동 채점을 켜두면 재현율과 건당 처리 시간이 같이 표시됩니다

규격 위반(좌표 범위 초과, 길이 불일치 등)은 작업 로그에 남고, 심하면 작업이 중단됩니다.

---

## 문의

규격에 안 맞는 구조로 모델을 만들었거나 애매한 부분이 있으면 먼저 알려주세요.
어댑터를 추가하는 게 모델을 고치는 것보다 쉬운 경우가 많습니다.
