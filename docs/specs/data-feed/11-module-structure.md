# DataFeed 모듈 세부 설계 - 모듈 구조

> 인덱스: [README.md](README.md)

# 모듈 구조

> 파일 구조: [docs/architecture/generated/project-structure.md](../../architecture/generated/project-structure.md) 참조

### 의존성 흐름

```
ante feed CLI ──→ config.py (FeedConfig)
  │                  │
  ├──────────────→ injector.py (FeedInjector)
  │
  ▼
pipeline/orchestrator ──────────────────────────────
  │          │           │           │            │
  ▼          ▼           ▼           ▼            ▼
sources/   transform/   ante.data   pipeline/    report/
                         · store    checkpoint   generator
                         · normalizer
                         · schemas  scheduler
```

**핵심 규칙:**
- `sources/`, `transform/`는 **서로 의존하지 않음** (orchestrator가 연결)
- **저장은 `ante.data.store.ParquetStore`를 통해서만** — 자체 Parquet 구현 없음
- **정규화는 `ante.data.normalizer`를 통해서만** — 자체 normalize 모듈 없음
- 외부 API 의존성은 `sources/` 안에만 존재
- `transform/`은 **순수 함수** — DataFrame in → DataFrame out

파일마다의 역할: [`project-structure.md`](../../architecture/generated/project-structure.md)의 `src/ante/feed/`.
