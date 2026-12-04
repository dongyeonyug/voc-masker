# models

엔진(마스킹 모델) 폴더를 여기에 넣습니다. 프로그램을 켜면 자동으로 인식합니다.

```
models/
└─ v4-홍길동/
   ├─ engine.json     필수
   ├─ adapter.py      adapter 가 custom 일 때만
   └─ (모델 파일들)
```

규격은 [`../docs/ENGINE_SPEC.md`](../docs/ENGINE_SPEC.md) 를 보세요.

이 폴더의 내용은 git 에 올리지 않습니다 (용량). 별도로 전달합니다.
등록된 엔진이 없으면 내장 더미 엔진(regex-dummy)으로 동작합니다 — 개발·확인용이며 성능 근거로 쓸 수 없습니다.
