# Broker Adapter 모듈 세부 설계 - 어댑터 계층 구조

> 인덱스: [README.md](README.md)

# 어댑터 계층 구조

```
BrokerAdapter (ABC)
├── TestBrokerAdapter        — 개발/검증용 테스트 브로커
├── KISBaseAdapter (ABC)     — KIS 공통 레이어 (인증, HTTP, 에러 처리)
│   ├── KISDomesticAdapter   — 국내주식 전용 (기존 KISAdapter 리네이밍)
│   └── KISOverseasAdapter   — 해외주식 전용 (가상 전용)
└── (향후) IBAdapter 등
```

> `KISOverseasAdapter`의 계좌는 가상 모드로만 만들 수 있다([09](09-kis-overseas-adapter.md)).
