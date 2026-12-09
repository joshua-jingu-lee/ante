# Strategy 모듈 세부 설계 - 설계 결정 - 전략 등록 플로우

> 인덱스: [03-design-decisions.md](03-design-decisions.md) | 모듈 인덱스: [README.md](README.md)

# 전략 등록 플로우

CLI 명령 시그니처와 실행 분류의 SSOT는
[cli/03-commands.md](../cli/03-commands.md#ante-strategy--전략-관리)다. Strategy
문서는 등록 플로우와 도메인 동작만 정의한다.

```
Agent: 전략 파일 작성 (strategies/momentum_breakout.py)
  ↓
CLI: ante strategy submit strategies/momentum_breakout.py
  ↓
원본을 한 번 읽어 관리 사본으로 쓴다 (strategy_store/<무작위 이름>/momentum_breakout.py)
  ↓
StrategyValidator.validate(사본)
  ├─ 실패: 에러 메시지 출력, 등록 차단
  └─ 성공: (경고 있으면 함께 출력)
       ↓
     StrategyLoader.load(사본)  — 실제 import 테스트
       ├─ 실패: 런타임 에러 출력, 등록 차단
       └─ 성공: StrategyMeta 추출
            ↓
          StrategyRegistry.register(filepath=사본, source_filepath=원본)
            ↓
          "전략 등록 완료: momentum_breakout_v1.0.0"
```

등록부에 행을 쓰는 단계(`StrategyRegistry.register()` 호출)에 들어가기 전의 실패·인터럽트와,
그 단계에서 난 오류(같은 전략 ID의 재등록, DB 오류)는 그 제출이 만든 사본 디렉터리를 지운다(정리의 실패는 경고).
행을 쓰는 단계의 인터럽트·취소는 커밋 여부를 알 수 없으므로 사본을 남긴다. 등록 행의 INSERT가 커밋 지점이다.
이렇게 남은 사본과 프로세스가 죽어 남은 사본 가운데 어떤 행도 가리키지 않는 것은 로드되지 않는다(청소하지 않는다).

`submit` 결과로 생성된 `strategy_id`가 봇 생성의 입력이다. 등록만 된(`registered`) 전략은 직접 경로(`bot create`·`bot update --strategy`)로
가상 계좌의 봇에만 묶을 수 있고, 실전 계좌의 봇과 결재 경로에는 `strategy_adopt` 결재로 채택된 뒤에 묶는다
([03-10](03-10-strategy-registry.md)). `ante bot create`는 전략 파일 경로를 직접 받지 않는다.

**단계별 설명**:
0. **관리 사본** ([03-10](03-10-strategy-registry.md#관리-사본)): 원본을 한 번만 읽고, 그 바이트를 사본으로 쓴다. 이후 단계는 모두 사본을 읽으므로 검증한 내용과 등록되는 내용이 같다
1. **정적 검증** (StrategyValidator): 코드 실행 없이 AST 분석
2. **로드 테스트** (StrategyLoader): 실제 import하여 런타임 오류 확인
3. **메타 추출 + 등록** (StrategyRegistry): meta 정보로 레코드 생성. 등록 직전에 `meta.name`·`meta.version` 을 [03-01](03-01-strategy-interface.md#strategymeta-핵심-필드) 의 형식으로 한 번 더 본다 — 로드 테스트가 전략 인스턴스를 만들고 `get_rationale()`·`get_risks()` 를 부른 뒤의 값이다(정적 검증이 읽지 못한 값을 위한 검사). 어기면 정적 검증의 실패와 같은 꼴(`stage: validate`, 새 오류 코드 없음)로 거부하고, 행을 쓰는 단계 전의 실패이므로 사본을 지운다. 이 형식 검사는 새 제출에만 한다 — 이미 등록된 전략(이행·복원·배정)에는 적용하지 않는다([03-09](03-09-strategy-validator.md) 항목 10)

**등록된 전략의 내용은 바뀌지 않는다 — 바꾸려면 새 버전으로 제출한다.** 제출 뒤 원본 파일을
편집하거나 지워도 등록된 전략에는 영향이 없다. 봇 생성·서버 기동의 복원·전략 배정/교체는
등록부가 가리키는 사본을 로드한다(이 방식 이전의 등록은 [03-10 기존 등록의 이행](03-10-strategy-registry.md#기존-등록의-이행)).

제출의 출력(JSON·text)과 오류는 사본을 쓰기 전과 같다: `filepath`는 제출한 원본 경로이고,
원본을 읽을 수 없으면 검증 실패(`stage: validate`), 로드 실패 메시지의 경로도 원본 경로다.
사본을 쓰지 못하면 등록 단계의 실패(`stage: register`)다.
