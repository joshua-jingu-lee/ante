# Account 모듈 세부 설계 - CLI 인터페이스

> 인덱스: [README.md](README.md)

# CLI 인터페이스

CLI 명령 시그니처의 SSOT는
[cli/03-commands.md](../cli/03-commands.md#ante-account--계좌-관리)다. 이 문서는
Account 관점의 lifecycle 경계와 출력 예시만 설명한다. 입력 계약(비대화형 옵션 기반,
비밀값 우선순위, 위험 명령 `--yes` 요구)은 [cli/02-design-decisions.md — 비대화형 입력 계약](../cli/02-design-decisions.md#비대화형-입력-계약-cli-non-interactive-input-contract)을 따른다.

```bash
# 계좌 생성 (cold-path 전용 — 서버 정지 상태에서만 실행)
ante account create \
  --broker-type kis-domestic \
  --account-id domestic \
  --name "국내 주식" \
  --trading-mode live \
  --credential-env app_key=KIS_APP_KEY \
  --credential-env app_secret=KIS_APP_SECRET \
  --credential account_no=5012XXXX-01

# (대안) credential을 파일에서 읽기
ante account create \
  --broker-type kis-domestic \
  --account-id domestic \
  --name "국내 주식" \
  --trading-mode live \
  --credential-file app_key=/run/secrets/kis_app_key \
  --credential-file app_secret=/run/secrets/kis_app_secret \
  --credential account_no=5012XXXX-01

# (KIS 모의투자 엔드포인트 계좌) broker-specific 설정은 --broker-config로 전달
ante account create \
  --broker-type kis-domestic \
  --account-id domestic-demo \
  --name "국내 모의투자" \
  --trading-mode virtual \
  --credential-env app_key=KIS_PAPER_APP_KEY \
  --credential-env app_secret=KIS_PAPER_APP_SECRET \
  --credential account_no=5012XXXX-01 \
  --broker-config is_paper=true

# 계좌 목록
ante account list
ante account list --status active

# 계좌 상세
ante account info <account_id>

# 계좌 정지/활성화
ante account suspend <account_id>
ante account activate <account_id>

# 계좌 삭제 (소프트 딜리트, cold-path 전용 — --yes 필수)
ante account delete <account_id> --yes

# 인증 정보 조회 (마스킹)
ante account credentials <account_id>

# 인증 정보 재설정 (cold-path 전용 — 서버 정지 상태에서만 실행)
# "재설정" 의미상 BrokerPreset.required_credentials를 모두 충족해야 함 (부분 갱신 불가).
ante account set-credentials <account_id> \
  --credential-env app_key=KIS_APP_KEY \
  --credential-env app_secret=KIS_APP_SECRET \
  --credential account_no=5012XXXX-01

# 수수료율 고치기 (cold-path 전용)
ante account set-commission <account_id> --buy-rate 0.00014 --sell-rate 0.00214

# 시간대 고치기 (cold-path 전용)
# 실제 시장에 붙는 증권사 타입은 프리셋의 시간대만 받는다 (04-account-service.md 「증권사 타입과의 짝」)
ante account repair-timezone <account_id> <new_timezone>

# 시스템 전역 Kill Switch
ante system halt                    # 전체 거래 정지 (모든 ACTIVE 계좌를 SUSPENDED로 전환)
ante system clear-halt              # 전역 정지 해제 (모든 SUSPENDED 계좌를 ACTIVE로 복구; 봇 자동 재시작 아님)
```

### 런타임/Cold-path 분류

명령마다의 실행 분류: [`cli-execution.md`](../../architecture/generated/cli-execution.md) (코드에서 생성된다).

cold-path 전용 명령은 active Ante runtime guard로 서버 실행 여부를 먼저 확인한다.
1.0 정책상 동일 OS user/home server 기준으로 active runtime은 항상 단일이며,
runtime이 살아 있으면 `ACCOUNT_STRUCTURAL_CHANGE_REQUIRES_STOPPED_SERVER` 에러로 종료한다.
`ante account set-commission`은 이 확인의 뒤에 서버의 [실행 잠금](../config/03-design-decisions.md#10-단일-active-runtime-정책)을 쥔 채 저장하므로 서버의 기동과 겹치지 않는다.
나머지 cold-path 전용 명령(`cold_path`)은 이 확인을 DB를 고치기 전에 한 번만 한다(알려진 한계).
확인 뒤 서버가 기동해 그 전의 계좌 정보를 읽었으면, 기동 때의 설정 이관(`broker.is_paper`)이 그 계좌를 고칠 때 재설정한 자격 증명이 되돌아갈 수 있다 — 서버 기동과 겹쳤으면 서버를 멈추고 `ante account list`로 삭제를 확인하고, 자격 증명은 다시 재설정한다.
`ante account delete`는 IPC 런타임 커맨드가 아니다. cold-path CLI에서 직접
`AccountService.delete()`를 호출하며, 해당 계좌에 활성(non-deleted) 봇이 남아 있으면
삭제는 `AccountHasActiveBotsError`로 차단된다(orphan bot 무결성).
활성 봇이 남아 있으면 `ante bot remove <bot_id> --yes`로 먼저 제거한다. 서버 정지 중에
접수한 `bot remove`는 서버를 띄워 끝낸 뒤 계좌를 지운다.

### CLI 출력 예시

```
$ ante account create --broker-type mock --account-id paper --name "모의" --trading-mode virtual

계좌 "paper" 생성 완료 (TEST / KRW / mock)
  매수 수수료: 0%
  매도 수수료: 0%
  수수료율은 서버를 멈춘 때 ante account set-commission으로 고친다
```

JSON에는 두 요율이 `account info`의 JSON과 같은 글로 들어간다.

```
$ ante account list

 ID          이름        거래소   통화   브로커          상태
─────────────────────────────────────────────────────────────
 test        테스트      TEST     KRW    test            active
 domestic    국내 주식   KRX      KRW    kis-domestic    active
```

```
$ ante account info domestic

계좌 정보
─────────────────────────────────
  ID            : domestic
  이름          : 국내 주식
  거래소        : KRX
  통화          : KRW
  브로커        : kis-domestic
  매수 수수료   : 0.000%
  매도 수수료   : 0.000%
  거래 모드     : live
  상태          : active
  소속 봇       : 2개 (실행 중 1개)
  생성일        : 2026-03-15
```

```
$ ante account credentials domestic

인증 정보 (domestic)
─────────────────────────────────
  APP KEY       : PSxx****xxxx
  APP SECRET    : ************
  계좌번호      : 5012****-01
```

> 파일 구조: [docs/architecture/generated/project-structure.md](../../architecture/generated/project-structure.md) 참조
