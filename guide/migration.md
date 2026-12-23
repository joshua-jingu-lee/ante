# CLI JSON 출력 마이그레이션

`--format json` 출력을 스크립트나 에이전트로 읽고 있다면, 이 문서에서 고쳐야 할 경로를 찾으세요.

> [!NOTE]
> 이 문서는 명령이 직접 만든 JSON 성공 출력을 내던 CLI 명령을 공통 성공 봉투로 옮긴 뒤 처음 나오는 릴리스에 맞춘 스냅샷입니다. 옮긴 대상은 `feed`·`init`·`update`와 `signal connect`를 뺀 계약 명령입니다(`system start`는 전부터 봉투를 직접 냅니다). 이 문서는 그 전환과 그에 딸린 실패 출력의 변경, 그리고 아래 절마다 적은 그 뒤의 변경만 다룹니다. 종료 코드가 바뀌는 명령은 절마다 따로 적고, [바뀌지 않은 것](#-바뀌지-않은-것)의 종료 코드 항목이 그 절들을 가리킵니다. 명령과 옵션의 현재 목록은 [CLI 레퍼런스](cli.md)에 있습니다.

## 요약

명령 67개의 JSON 성공 출력이 공통 봉투로 바뀌었습니다. 봉투의 모양은 `{"status": "ok", "message": …, "data": …}`입니다. 전에는 이 명령들이 자기 객체나 배열을 최상위에 그대로 냈습니다. 이제는 그 객체가 키 하나 바뀌지 않고 `data` 아래에 들어가고, 배열은 `data`의 키 하나 아래에 들어갑니다. 이로써 `feed`·`init`·`update`(각자의 JSON을 직접 냅니다)와 `signal connect`(성공 봉투가 없는 스트림)를 뺀 명령의 성공 출력을 같은 방법으로 읽을 수 있습니다.

다음은 바뀌지 않았습니다.

- text 출력. 예외는 [실패 출력](#-실패-출력의-변경)과 [`strategy info`의 text 출력 변경](#strategy-info의-text-출력-변경)에 적은 것뿐입니다.
- 종료 코드. 바뀌는 명령은 절마다 따로 적고, [바뀌지 않은 것](#-바뀌지-않은-것)의 종료 코드 항목이 그 절들을 가리킵니다.

```text
# 전
{"bots": [...]}

# 뒤
{"status": "ok", "message": "", "data": {"bots": [...]}}
```

옮겨진 명령의 봉투 `message`는 빈 문자열(`""`)입니다. 옛 payload 안에 있던 `message` 키는 `.data.message`에 남습니다(아래 표).

---

## ⚠️ 오류 없이 다른 값을 주는 자리

옛 출력이 최상위에 `status`·`message`·`data` 키를 갖고 있던 명령이 있습니다. 봉투도 같은 이름의 키를 최상위에 둡니다. 그래서 옛 경로를 그대로 읽는 스크립트는 실패하지 않고, 봉투의 값을 옛 값으로 알고 계속 돕니다. 다른 자리는 키가 사라지므로 스크립트가 바로 실패합니다. 이 표부터 확인하세요.

### 최상위 `.status`가 도메인 상태였던 명령

이제 최상위 `.status`는 늘 `"ok"`입니다. 옛 값은 `.data.status`에 있습니다.

| 명령 | 옛 `.status` 값의 예 | 고칠 경로 |
|------|----------------------|-----------|
| `account info` | `"active"` (계좌 상태) | `.status` → `.data.status` |
| `member info` | `"active"` (멤버 상태) | `.status` → `.data.status` |
| `member update-scopes` | `"active"` (멤버 상태) | `.status` → `.data.status` |
| `approval info` | `"pending"` (결재 상태) | `.status` → `.data.status` |
| `bot info` | `"stopped"` (봇 상태) | `.status` → `.data.status` |
| `strategy info` | `"registered"` (전략 상태) | `.status` → `.data.status` |
| `strategy set-status` | `"adopted"` (바꾼 전략 상태) | `.status` → `.data.status` |
| `trade info` | `"filled"` (거래 상태) | `.status` → `.data.status` |
| `report view` | `"submitted"` (리포트 상태) | `.status` → `.data.status` |
| `config set` | `"success"` (설정 반영 결과) | `.status` → `.data.status` |

### 최상위 `.message`에 안내 문장을 싣던 명령

이제 최상위 `.message`는 봉투의 것이고 `""`입니다. 옛 문장은 `.data.message`에 있습니다.

| 명령 | 언제 | 옛 `.message` 값의 예 |
|------|------|------------------------|
| `account list` | 빈 결과 | `"등록된 계좌가 없습니다."` |
| `account credentials` | 인증 정보 없음 | `"등록된 인증 정보가 없습니다."` |
| `account set-credentials` | 인증 정보가 필요 없는 브로커 | `"브로커 '…'에는 인증 정보가 필요하지 않습니다."` |
| `member list` | 빈 결과 | `"등록된 멤버가 없습니다."` |
| `bot list` | 빈 결과 | `"등록된 봇이 없습니다."` |
| `bot positions` | 빈 결과 | `"보유 포지션 없음"` |
| `broker positions` | 빈 결과 | `"보유 종목 없음"` |
| `strategy list` | 빈 결과 | `"등록된 전략 없음"` |
| `backtest history` | 빈 결과 | `"'<전략>' 백테스트 이력이 없습니다."` |
| `data validate` | 검증할 데이터 없음 | `"검증할 데이터가 없습니다."` |
| `trade list` | 빈 결과 | `"거래 내역 없음"` |
| `audit list` | 빈 결과 | `"감사 로그가 없습니다."` |
| `report performance` | 빈 결과 | `"집계 데이터가 없습니다."` |
| `rule list` | 빈 결과 | `"등록된 룰이 없습니다."` |
| `instrument sync` | 늘 | `"동기화 완료: 신규 N건, 갱신 N건, 상폐 N건"` |

### 최상위 `.data`가 배열이던 명령

| 명령 | 고칠 경로 |
|------|-----------|
| `treasury portfolio history` | `.data` → `.data.data` (`start_date`·`end_date`는 `.data.start_date`·`.data.end_date`) |

---

## 🔑 비밀값의 위치

비밀값이 stdout에 나가는 스트림과 횟수(한 번)는 그대로입니다. JSON 안의 자리만 바뀌었습니다.

| 명령 | 전 | 뒤 |
|------|----|----|
| `member register` | `.token` | `.data.token` |
| `member rotate-token` | `.token` | `.data.token` |
| `member regenerate-recovery-key` | `.recovery_key` | `.data.recovery_key` |
| `bot signal-key` (조회) | `.signal_key` | `.data.signal_key` |
| `bot signal-key --rotate` | `.data.signal_key` | 그대로 (전부터 봉투였다) |

```bash
# 전
ante member register --id agent-2 --type agent --name "새 에이전트" --format json | jq -r '.token'
# 뒤
ante member register --id agent-2 --type agent --name "새 에이전트" --format json | jq -r '.data.token'
```

---

## 📋 배열을 그대로 내던 명령

배열은 `data`의 키 하나 아래에 들어갑니다. 그 키는 명령마다 정해져 있습니다.

| 명령 | 뒤의 경로 |
|------|-----------|
| `approval list` | `.data.approvals` |
| `approval audit-types` | `.data.approvals` |
| `instrument list` | `.data.instruments` |
| `instrument search` | `.data.instruments` |
| `report list` | `.data.reports` |
| `treasury snapshot` (`--from`/`--to`) | `.data.snapshots` |

`instrument list`와 `instrument search`는 빈 결과도 행이 있을 때와 같이 `.data.instruments`(빈 배열) 하나를 냅니다. 전에는 빈 결과일 때 배열이 아니라 객체를 냈습니다(`instrument list`는 `instruments`·`count`, `instrument search`는 `results`·`count`).

`treasury snapshot`은 옵션에 따라 모양이 다릅니다. `--from`/`--to`는 배열이라 `.data.snapshots` 아래에 들어갑니다. 날짜 하나를 조회하면(`--date` 또는 생략 시 가장 최근 스냅샷) 전부터 객체를 냈고, 그 객체가 `.data` 아래에 키 그대로 들어갑니다.

```bash
# 전
ante approval list --format json | jq '.[] | .id'
# 뒤
ante approval list --format json | jq '.data.approvals[] | .id'
```

---

## 📦 명령군별 전 → 뒤

일반 규칙은 하나입니다. 옛 객체는 키 하나 바뀌지 않고 `.data` 아래에 들어가며, 옛 객체 안의 `message` 키도 `.data` 안에 남습니다. 예외로, 빈 결과가 행이 있을 때와 다른 키를 내던 명령은 빈 결과에도 행의 키를 냅니다(「뒤」 칸에 적었습니다). 배열은 `.data.<키>` 아래에 들어갑니다(키는 위 표). 「전」 칸의 `/`는 분기(빈 결과, 서버 가동 여부 등)마다 다른 모양을 나눕니다.

```bash
# 전
ante bot list --format json | jq '.bots[]'
# 뒤
ante bot list --format json | jq '.data.bots[]'

# 전
ante config set system.log_level DEBUG --format json | jq -r '.value'
# 뒤
ante config set system.log_level DEBUG --format json | jq -r '.data.value'
```

### account 4개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `account list` | {`accounts`} / {`message`·`accounts`} | `.data` 아래 같은 키 | 빈 결과일 때 `.message` → `.data.message` |
| `account info` | {`account_id`·`name`·`exchange`·`currency`·`broker_type`·`trading_mode` 외 7개} | `.data` 아래 같은 키 | `.status` → `.data.status` |
| `account credentials` | {`account_id`·`credentials`} / {`message`·`credentials`} | `.data` 아래 같은 키. 인증 정보가 없을 때도 `account_id`가 있다 | 인증 정보가 없을 때 `.message` → `.data.message` |
| `account set-credentials` | {`message`} | `.data` 아래 같은 키 | 인증 정보가 필요 없는 브로커일 때만 바뀜(`.message` → `.data.message`). 재설정 성공은 전부터 봉투 |

### member 7개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `member list` | {`message`·`members`} / {`members`} | `.data` 아래 같은 키 | 빈 결과일 때 `.message` → `.data.message` |
| `member info` | {`member_id`·`type`·`role`·`org`·`name`·`emoji` 외 5개} | `.data` 아래 같은 키 | `.status` → `.data.status` |
| `member list-invalid-roles` | {`recommended_action`·`valid_roles`·`actionable_count`·`legacy_revoked_count`·`actionable`·`legacy_revoked`} | `.data` 아래 같은 키 |  |
| `member register` | {`member_id`·`type`·`role`·`org`·`name`·`token`} | `.data` 아래 같은 키 | 비밀값 `.token` → `.data.token` |
| `member update-scopes` | {`member_id`·`scopes`·`status`} | `.data` 아래 같은 키 | `.status` → `.data.status` |
| `member rotate-token` | {`member_id`·`token`} | `.data` 아래 같은 키 | 비밀값 `.token` → `.data.token` |
| `member regenerate-recovery-key` | {`recovery_key`} | `.data` 아래 같은 키 | 비밀값 `.recovery_key` → `.data.recovery_key` |

### approval 3개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `approval list` | 배열 | `data.approvals` |  |
| `approval info` | {`id`·`type`·`status`·`requester`·`title`·`body` 외 9개} | `.data` 아래 같은 키 | `.status` → `.data.status` |
| `approval audit-types` | 배열 | `data.approvals` |  |

### bot 9개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `bot list` | {`message`·`bots`} / {`bots`} | `.data` 아래 같은 키 | 빈 결과일 때 `.message` → `.data.message` |
| `bot info` | {`bot_id`·`name`·`strategy_id`·`account_id`·`status`·`interval_seconds` 외 1개} / {`bot_id`·`name`·`strategy_id`·`status`} | `.data` 아래 같은 키 | `.status` → `.data.status` |
| `bot signal-key` | {`bot_id`·`signal_key`} | `.data` 아래 같은 키 | 비밀값 `.signal_key` → `.data.signal_key`. `--rotate`는 전부터 봉투 |
| `bot positions` | {`message`·`positions`} / {`positions`} | `.data` 아래 같은 키 | 빈 결과일 때 `.message` → `.data.message` |
| `bot update` | {`bot_id`·`updates`·`bot`} | `.data` 아래 같은 키 |  |
| `bot logs` | {`bot_id`·`logs`·`total`} | `.data` 아래 같은 키 |  |
| `bot start` | {`bot`} | `.data` 아래 같은 키 |  |
| `bot stop` | {`bot`} | `.data` 아래 같은 키 |  |
| `bot status` | {`bot`} | `.data` 아래 같은 키 |  |

### treasury 7개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `treasury status` | {`currency`·`account_balance`·`purchasable_amount`·`total_evaluation`·`purchase_amount`·`eval_amount` 외 15개} | `.data` 아래 같은 키 |  |
| `treasury transactions` | {`items`·`total`} | `.data` 아래 같은 키 |  |
| `treasury budgets` | {`budgets`} | `.data` 아래 같은 키 |  |
| `treasury set-balance` | {`account_id`·`total_balance`·`updated_at`} | `.data` 아래 같은 키 |  |
| `treasury snapshot` | {`account_id`·`snapshot_date`·`total_asset`·`ante_eval_amount`·`ante_purchase_amount`·`unallocated` 외 8개} / 배열 | `.data` 아래 같은 키 / `data.snapshots` | `--from`/`--to`는 배열 → `data.snapshots`. 날짜 하나는 객체 |
| `treasury portfolio value` | {`total_value`·`daily_pnl`·`daily_return`·`unrealized_pnl`·`accounts`·`updated_at`} | `.data` 아래 같은 키 |  |
| `treasury portfolio history` | {`data`·`start_date`·`end_date`} | `.data` 아래 같은 키 | `.data` → `.data.data` |

### strategy 6개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `strategy submit` | {`submitted`·`strategy_id`·`name`·`version`·`description`·`author_name` 외 4개} | `.data` 아래 같은 키 |  |
| `strategy list` | {`message`·`strategies`} / {`strategies`} | `.data` 아래 같은 키 | 빈 결과일 때 `.message` → `.data.message` |
| `strategy info` | {`strategy_id`·`name`·`version`·`status`·`description`·`author_name` 외 4개} / {`strategy_id`·`name`·`version`·`status`·`description`·`author_name` 외 9개} / {`strategy_id`·`name`·`version`·`status`·`description`·`author_name` 외 8개} | `.data` 아래 같은 키 | `.status` → `.data.status` |
| `strategy performance` | {`strategy_name`·`strategy_id`·`metrics`} | `.data` 아래 같은 키 |  |
| `strategy set-status` | {`strategy_id`·`status`} / {`strategy_id`·`status`·`name`·`version`} | `.data` 아래 같은 키 | `.status` → `.data.status` |
| `strategy summary` | {`strategy_id`·`period`·`items`} | `.data` 아래 같은 키 |  |

### broker 5개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `broker status` | {`connected`·`healthy`·`exchange`} / {`connected`·`healthy`·`error`} | `.data` 아래 같은 키 |  |
| `broker balance` | {`cash`·`total_assets`·`purchase_amount`·`eval_amount`·`total_profit_loss`·`substitute_amount` 외 2개} | `.data` 아래 같은 키 |  |
| `broker positions` | {`message`·`positions`} / {`positions`} | `.data` 아래 같은 키 | 빈 결과일 때 `.message` → `.data.message` |
| `broker order-history` | {`orders`} | `.data` 아래 같은 키 |  |
| `broker reconcile` | {`total_symbols`·`discrepancies`·`match`·`fix_applied`·`corrections`} | `.data` 아래 같은 키 |  |

### data 6개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `data list` | {`datasets`·`count`} | `.data` 아래 같은 키 |  |
| `data info` | {`dataset`·`preview`} | `.data` 아래 같은 키 |  |
| `data delete` | {`dataset_id`·`symbol`·`timeframe`·`data_type`·`path`·`deleted`} | `.data` 아래 같은 키 |  |
| `data schema` | {`timestamp`·`symbol`·`open`·`high`·`low`·`close` 외 3개} | `.data` 아래 같은 키 |  |
| `data storage` | {`total_bytes`·`total_mb`·`by_timeframe`} | `.data` 아래 같은 키 |  |
| `data validate` | {`message`·`results`} / {`results`·`summary`} | `.data` 아래 같은 키. 검증할 데이터가 없을 때도 `summary`(값은 0과 `false`)가 있다 | 검증할 데이터가 없을 때 `.message` → `.data.message` |

### instrument 4개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `instrument list` | {`instruments`·`count`} / 배열 | `data.instruments` | 빈 결과도 `data.instruments`(빈 배열). `count` 없음 |
| `instrument sync` | {`sync_result`·`message`} | `.data` 아래 같은 키 | `.message` → `.data.message` |
| `instrument search` | {`results`·`count`} / 배열 | `data.instruments` | 빈 결과도 `data.instruments`(빈 배열). `results`·`count` 없음 |
| `instrument import` | {`dry_run`·`total`·`preview`} | `.data` 아래 같은 키 | `--dry-run`만 바뀜. 실제 import는 전부터 봉투 |

### trade 2개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `trade list` | {`message`·`trades`} / {`trades`} | `.data` 아래 같은 키 | 빈 결과일 때 `.message` → `.data.message` |
| `trade info` | {`trade_id`·`bot_id`·`strategy_id`·`symbol`·`side`·`quantity` 외 7개} | `.data` 아래 같은 키 | `.status` → `.data.status` |

### backtest 2개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `backtest run` | {`strategy`·`period`·`initial_balance`·`final_balance`·`total_return_pct`·`total_trades` 외 9개} | `.data` 아래 같은 키 |  |
| `backtest history` | {`message`·`runs`} / {`strategy_name`·`runs`} | `.data` 아래 같은 키. 빈 결과일 때도 `strategy_name`이 있다 | 빈 결과일 때 `.message` → `.data.message` |

### report 4개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `report schema` | {`required_fields`·`optional_fields`·`format`·`example`} | `.data` 아래 같은 키 |  |
| `report list` | 배열 | `data.reports` |  |
| `report performance` | {`message`·`summaries`} / {`period`·`summaries`} | `.data` 아래 같은 키. 빈 결과일 때도 `period`가 있다 | 빈 결과일 때 `.message` → `.data.message` |
| `report view` | {`report_id`·`strategy`·`status`·`submitted_at`·`submitted_by`·`backtest_period` 외 10개} | `.data` 아래 같은 키 | `.status` → `.data.status` |

### system 1개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `system status` | {`trading_state`·`bot_count`} | `.data` 아래 같은 키 |  |

### config 3개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `config get` | {`key`·`value`·`source`} / {`configs`} | `.data` 아래 같은 키 |  |
| `config set` | {`status`·`key`·`value`} | `.data` 아래 같은 키 | `.status` → `.data.status` |
| `config history` | {`key`·`history`} | `.data` 아래 같은 키 |  |

### rule 3개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `rule list` | {`message`·`rules`} / {`rules`} | `.data` 아래 같은 키 | 빈 결과일 때 `.message` → `.data.message` |
| `rule info` | {`rule_id`·`name`·`scope`·`enabled`·`priority`·`description`} | `.data` 아래 같은 키 |  |
| `rule update` | {`account_id`·`rule_type`·`rule`} / {`account_id`·`rule_type`} | `.data` 아래 같은 키 |  |

### audit 1개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `audit list` | {`message`·`logs`} / {`logs`} | `.data` 아래 같은 키 | 빈 결과일 때 `.message` → `.data.message` |

---

## ❌ 실패 출력의 변경

JSON 모드의 실패는 다음 모양의 에러 봉투로 stdout에 한 줄로 나갑니다. text 모드의 실패는 stderr에 `Error: <code>: <message>` 줄을 냅니다. 다음 자리에서는 그 줄의 앞이나 뒤로 줄이 더 나갑니다.

- `strategy validate`·`strategy submit`의 검증 실패(text): 첫 줄 뒤에 오류마다 `  - <오류>` 줄이 이어지고, `validate`는 경고마다 `  [warn] <경고>` 줄도 이어집니다.
- `update`의 마이그레이션 실패(text): 에러 줄 앞에 마이그레이션 실패·롤백 안내 줄이 먼저 나갑니다(stderr. 롤백이 끝났다는 안내는 stdout).
- `init`이 master를 만든 뒤 테스트 계좌 생성에 실패할 때(JSON): 에러 봉투 앞에 복구용 한 줄 JSON이 stderr로 먼저 나갑니다.

```json
{"status": "error", "code": "<STABLE_ERROR_CODE>", "message": "<사람이 읽는 메시지>", "details": {"stage": "load"}}
```

`details`는 선택 키라서 상세가 있는 실패에만 있습니다. 에러 봉투의 JSON은 비 ASCII 문자를 `\uXXXX`로 이스케이프합니다. JSON 파서로 읽으면 원래 문자열이 나옵니다.

### `strategy validate`·`strategy submit`

| 자리 | 전 | 뒤 |
|------|----|----|
| `validate` 실패 (text) | `Error: Validation failed: <파일>` | `Error: STRATEGY_VALIDATION_FAILED: Validation failed: <파일>` |
| `validate` 실패 (JSON) | 여러 줄. `{"status": "error", "code", "message", "data": {"valid": false, "errors": [...], "warnings": [...]}}` | 한 줄. `{"status": "error", "code", "message", "details": {"errors": [...], "warnings": [...]}}` |
| `submit` 검증 실패 (text) | `Error: Validation failed: <파일>` | `Error: STRATEGY_VALIDATION_ERROR: Validation failed: <파일>` |
| `submit` 검증 실패 (JSON) | `{"submitted": false, "stage": "validate", "code", "errors": [...]}` | `{"status": "error", "code", "message", "details": {"stage": "validate", "errors": [...]}}` |
| `submit` 로드 실패 (JSON) | `{"submitted": false, "stage": "load", "code": "STRATEGY_LOAD_ERROR", "error": "<원인>"}` | `{"status": "error", "code": "STRATEGY_LOAD_ERROR", "message": "Load test failed: <원인>", "details": {"stage": "load"}}` |
| `submit` meta 실패 (JSON) | `{"submitted": false, "stage": "meta_validation", "code": "STRATEGY_VALIDATION_ERROR", "error": "<한국어 문장>"}` | `{"status": "error", "code": "STRATEGY_VALIDATION_ERROR", "message": "Invalid meta shape: expected StrategyMeta, got <타입>", "details": {"stage": "meta_validation"}}` |
| `submit` 등록 실패 (JSON) | `{"submitted": false, "stage": "register", "code": <예외의 code, 기본 "STRATEGY_ERROR">, "error": "<원인>"}` | `{"status": "error", "code": <예외의 code, 기본 "STRATEGY_ERROR">, "message": "<원인>", "details": {"stage": "register"}}` |

`submit`의 실패 출력에서 바뀐 것은 다음과 같습니다.

- `submitted: false`가 사라지고 `status: "error"`가 그 자리를 맡습니다.
- `stage`는 `.details.stage`로, `errors`는 `.details.errors`로 옮겨졌습니다.
- `error`는 `.message`가 됩니다. 로드 실패와 meta 실패의 `.message`는 text 출력의 문장과 같습니다.

### `signal connect`

연결 실패의 text 출력(stderr)에 `Error: <code>: ` 접두가 붙습니다. JSON 모드에서 연결 실패 다섯 자리(소켓 없음·연결 거부·시간 초과·응답 끊김·데몬 거부)는 전부터 에러 봉투를 냈고 그대로입니다. 종료 코드(1)도 그대로입니다.

| 실패 | 전 (text) | 뒤 (text) |
|------|-----------|-----------|
| 소켓 없음·연결 거부·응답 끊김 | `<서버 미기동 안내>` | `Error: IPC_SERVER_NOT_RUNNING: <서버 미기동 안내>` |
| 시간 초과 | `서버 응답 시간 초과` | `Error: IPC_TIMEOUT: 서버 응답 시간 초과` |
| 데몬이 거부 | `Invalid signal key` 등 | `Error: INVALID_SIGNAL_KEY: Invalid signal key` 등 |

---

## `strategy info`의 text 출력 변경

`get_params()`가 Mapping이 아닌 값을 돌려주거나 `get_risks()`가 리스트·튜플이 아닌 값을 돌려주는 전략에서 `strategy info`의 text 출력과 종료 코드가 달라졌습니다. 비어 있는 값은 전과 같이 생략됩니다. 그 밖의 전략은 아래의 stderr 경고 한 줄을 빼고 text 출력과 종료 코드가 그대로입니다.

- 이제: 그 값이 내장 타입만으로 이루어져 있으면 `파라미터`·`리스크` 줄에 `repr` 한 줄로 내고 종료 코드 0으로 끝납니다.
- 전에는: 값의 종류에 따라 달랐습니다. 분류되지 않은 오류(`Error: EXECUTION_ERROR: …`, 종료 코드 1)로 끝나거나(예: 리스트 파라미터, 숫자 위험 고지), 항목·글자마다 한 줄을 냈습니다(예: 문자열 위험 고지).

이와 별개로, 전략 파일을 로드·인스턴스화하거나 메타를 읽다 실패하면 text·JSON 두 모드 모두 stderr에 경고 한 줄이 새로 나옵니다. stdout과 종료 코드는 전과 같습니다.

---

## `bot start`·`bot stop`·`bot remove`의 오류 코드와 기다리는 시간

`bot stop`은 서버의 답을 4분, 서버 실행 중의 `bot remove`는 6분까지 기다립니다(전에는 30초). 다른 명령은 30초 그대로입니다. 시작과 정지의 오류 코드는 아래 칸에서 바뀝니다. 바뀌는 것은 JSON의 `code`와 text의 `Error: <code>:` 머리이고, 종료 코드(1)는 그대로입니다.

| 칸 | 전 | 뒤 |
|----|----|----|
| 없는 봇의 시작·정지 | `BOT_NOT_FOUND` | 같음 |
| 삭제 중이거나 조회 뒤 삭제가 끝난 봇의 시작 | `BOT_STATE_CONFLICT` | `BOT_NOT_FOUND` |
| `stop_bot()`이 `BotNotFoundError`를 올린 정지 | `BOT_STATE_CONFLICT` | `BOT_NOT_FOUND` |
| 삭제 중인 봇의 정지 | 봇의 상태로 정함 | 같음 |

---

## 봇의 수명주기를 감독자가 맡은 뒤의 출력

서버는 봇마다 감독자 하나로 시작·정지·삭제를 처리합니다. 봇 명령은 멱등합니다 — 이미 그 상태이거나 그리로 가는 중이면 성공합니다. 종료 코드의 규칙(실패는 1)은 그대로이고, 아래 칸의 JSON, 오류 코드, 성공과 실패, 봇의 상태, 알림이 바뀝니다.

| 칸 | 전 | 뒤 |
|----|----|----|
| `bot stop`의 JSON | `data.bot` | `data.bot`에 더해 `data.cleanup`(`cancelled`, `failed`, `lookup_failed`, `incomplete`, `steps_failed`) |
| `bot remove`의 JSON | `data.removed`, `data.bot_id` | 더해 `data.cleanup`. 서버가 멈춘 동안의 삭제는 접수만 하므로(아래 칸) `cancelled`·`failed`·`incomplete`·`steps_failed`는 0, `lookup_failed`는 `false` |
| 서버가 멈춘 동안의 `bot remove` | 시그널 키 폐기, 스냅샷 삭제, 예산 환수, 삭제 표시를 바로 하고(주문은 정리하지 않음) 「봇 삭제 완료(cold-path): <bot_id>」 | 삭제의 의도만 적고 「봇 삭제 접수 — 다음 기동에서 정리: <bot_id>」. `data.signal_key_revoked`는 `false`, `data.budget_released`는 0. 다음 기동이 열린 주문의 취소와 예산 환수까지 삭제의 단계를 모두 밟는다. 그때까지 그 봇은 목록에 남고 그 계좌의 `account delete`는 거부된다 |
| 실행 중인 봇의 `bot start` | `BOT_STATE_CONFLICT`(종료 코드 1) | 성공(실행은 그대로 하나) |
| 정지 중인 봇의 `bot stop`·`bot start` | `BOT_STATE_CONFLICT`(종료 코드 1) | `bot stop`은 같은 정지의 답을 받아 성공. `bot start`는 그 정지가 끝난 뒤 시작하고 성공(그 사이에 다시 정지하면 `BOT_STATE_CONFLICT`) |
| 텔레그램 `/stop`과 다른 요청이 겹친 정지의 「봇 중지」 알림 | 먼저 온 정지의 것 | 더 나가거나 빠질 수 있다 — 예: 텔레그램 `/stop`의 정지 중에 시작·재개나 삭제가 오면 나가고, 명령의 정지 뒤 시작을 기다리는 중에 텔레그램 `/stop`이 오면 빠진다(서버 종료 중에는 전달되지 않을 수 있다) |
| 에러(자동 재시작 대기)인 봇의 `bot start` | 시작, 재시작 횟수와 오류 메시지가 남고 「봇 시작」 알림 | 바로 시작, 횟수와 오류 메시지를 지우고 알림 없음 |
| 이미 멈춘 봇(생성됨·중지됨)의 `bot stop` | `BOT_STATE_CONFLICT` | 성공, `cleanup`의 `cancelled`·`failed`·`incomplete`·`steps_failed`는 0, `lookup_failed`는 `false` |
| 결재의 봇 정지가 이미 멈춘 봇을 만남 | 성공(충돌을 삼킴) | 성공(멱등). 감독자가 닫힌 봇이면 실행 실패 |
| 텔레그램 `/stop` — 생성됨·중지됨 | 「이미 중지된 봇입니다」 | 확인 없이 「상태: 이미 중지됨」 |
| 텔레그램 `/stop` — 에러(재시작 대기)·중지 중 | 「이미 중지된 봇입니다」 | 확인 뒤 정지, 머리의 「상태:」에 이전 상태 |
| 결재 `bot_resume`의 사전 검증 | 중지·에러만 통과 | 봇이 있으면 통과(실행 중이면 그대로 성공, 생성됨이면 시작) |
| 삭제 중인 봇의 `bot stop` | 봇의 상태로 정함 | `BOT_NOT_FOUND` |
| 열린 주문이나 예산 환수나 저장에서 멈춘 삭제 뒤의 `bot start` | `BOT_STATE_CONFLICT` | `BOT_NOT_FOUND` (그 삭제는 `BOT_STATE_CONFLICT`, 다시 삭제하면 처음 단계부터 돈다) |
| 열린 주문이 남은 봇의 `bot remove`, 결재 `bot_delete`(취소가 거절되거나 증권사에 닿지 않음, 이미 체결됐지만 아직 반영되지 않음) | 성공 — 주문이 열린 채 예산이 돌아옴 | 예산을 환수하지 않고 멈춘다: `BOT_STATE_CONFLICT`(종료 코드 1, 결재는 실행 실패), 「삭제가 끝나지 않은 봇입니다 — 다시 삭제하세요」, 「봇 정리 미완」 알림. 기동이 잇는 삭제도 같다. 봇은 목록에 남고 예산이 묶인다. 주문이 닫히면(취소, 체결의 반영, 날이 바뀐 뒤의 만료) 다시 삭제가 끝낸다. 만료는 체결의 조회가 성공해야 적히므로 실전 계좌의 증권사 연결이 돌아오지 않으면 그 봇과 계좌를 지울 수 없다. 멈춘 뒤 그 봇에 포지션이 생기면 새 결재 요청과 재상신은 사전 검증에서 거부된다 — 실행 실패한 결재를 다시 승인하거나 `ante bot remove`로 끝낸다 |
| 삭제 중이거나 삭제된 봇의 이미 요청된 주문(손절의 매도 포함)과 정정과 스탑, 정지된 계좌의 스탑 | 증권사로 나가거나 등록될 수 있음 | 나가거나 등록되지 않는다(열린 주문의 취소는 나간다). 봇의 까닭이면 정정은 `bot_deleted`로 거부되고(알림 없음), 주문과 스탑은 「삭제 중이거나 삭제된 봇의 주문을 내지 않음」(warning) 알림이 나가고, 매도였으면 포지션이 남으므로 직접 확인한다. 계좌의 까닭이면 「주문 차단: account not_ready」(error) 알림이 나간다 |
| 삭제 중인 봇의 `bot remove` | `BOT_NOT_FOUND` | 같은 삭제를 기다려 성공 |
| 삭제 중이거나 삭제가 멈춘 봇의 `treasury allocate`·`deallocate`, 결재 `budget_change` | 받음 | `TREASURY_BOT_NOT_STOPPED`(결재는 실행 실패) — 문구는 다시 삭제하라고 안내한다 |
| 없는 봇, 다른 계좌의 봇, 삭제 중이거나 삭제가 멈춘 봇의 결재 `budget_change` | 요청을 받음 | 요청·재상신은 `APPROVAL_VALIDATION_ERROR`. 요청 뒤에 봇이 없어지거나 계좌가 맞지 않으면 실행이 `BOT_NOT_FOUND`·`VALIDATION_ERROR`로 실패한다 |
| 실행 중·정지 중인 봇의 `bot update` | `EXECUTION_ERROR` | `BOT_STATE_CONFLICT` |
| 에러(자동 재시작 대기)인 봇의 `bot update`, 결재의 전략 교체·배정 | 받음 | `BOT_STATE_CONFLICT`(결재는 실행 실패) — 먼저 `bot stop`(예약된 재시작도 취소된다) |
| `bot list`·`bot status`·`bot info`의 봇 | 멈춘 사유 없음 | `stop_reason` 키(`command`, `approval`, `telegram`, `rule_engine`, `account_suspended`, `restart_exhausted`, `shutdown`, `server_restart`, 또는 `null`). 서버가 멈춘 동안의 `bot list`·`bot info`에도 이 키가 있고(아래 칸), `bot status`는 서버가 있어야 한다(`IPC_SERVER_NOT_RUNNING`) |
| 서버가 멈춘 동안의 `bot list`·`bot info` | 상태는 DB의 행(늘 생성됨), 사유는 `null`(`bot info`에는 키가 없음), 삭제가 끝난 봇도 `bot info`에 보임 | 상태와 `stop_reason`을 저장된 바라는 상태에서 채운다. 삭제가 적힌 봇은 목록에 남고(생성됨이나 중지됨, 사유 `null`), 삭제가 끝난 봇의 `bot info`는 `BOT_NOT_FOUND`(종료 코드 1) |
| 서버가 다시 뜬 뒤의 봇 | 모두 생성됨, 사유 `null`, 끝나지 않은 삭제는 되살아남 | 실행 중이던 봇은 중지됨과 `server_restart`(시작하지 않는다), 멈춘 봇은 중지됨과 저장된 사유, 한 번도 돌지 않은 봇은 생성됨. 끝나지 않은 삭제는 기동이 이어 간다 |
| 재시작 한도를 다 쓴 봇, 자동 재시작을 끈 봇의 실패 | 에러에 남고 주문을 정리하지 않음 | 스탑 만료·열린 주문 취소 뒤 중지됨, 사유 `restart_exhausted` |
| 시그널 수 초과 | 한도 전에도 「봇 에러」 알림과 재시작 횟수, 한도에서 중지됨과 「봇 중지」 | 한도 전에는 스텝 이벤트만, 한도에서 실행의 실패(에러와 자동 재시작 정책) |
| 계좌 정지를 만난 봇 | 실행 중은 중지됨, 에러(재시작 대기)는 에러에 남음 | 둘 다 정지 중을 거쳐 중지됨, 사유 `account_suspended` |
| 정리의 실패와 기한, 감독자의 결함 | 알림 없음 | 「봇 정리 미완 — 직접 확인 필요」(warning) 알림, 감독자가 예상 밖 예외로 멈추면 「봇 감독자 결함 — 닫힌 채 멈춤」(error) 알림과 그 봇의 명령 거부(서버를 다시 띄울 때까지) |
| 정지의 `on_stop` 예외 | 정지는 끝나고 명령은 실패 | 정지는 성공, 예외는 서버 로그 |
| 전략의 생성자나 `on_start`가 실패하는 `bot start`, 결재의 재개·배정 | `EXECUTION_ERROR`(종료 코드 1), 결재는 실행 실패 | 성공(종료 코드 0, 결재는 승인 완료), 그 실패는 봇의 실행의 실패(「봇 에러」 알림과 자동 재시작 정책) |

- 봇의 바라는 상태와 `stop_reason`은 DB의 새 표에 저장되어 서버가 다시 떠도 남습니다(위 칸). 자동 재시작 대기(에러)인 봇과 삭제가 멈춘 봇은 `null`입니다. 앞 버전으로 내리기 전에 서버를 띄워 끝나지 않은 봇 삭제(서버가 멈춘 동안 접수된 삭제 포함)를 끝내세요 — 앞 버전은 그 표를 읽지 않아, 내리면 다시 뜬 뒤 모든 봇이 생성됨으로 보이고 끝나지 않은 삭제가 되살아납니다.
- 계좌 정지(`account suspend`, `system halt`)는 봇의 정지를 기다리지 않고 돌아옵니다. 그 직후의 `bot list`에는 정지 중(`stopping`)인 봇이 보일 수 있습니다.
- 설정 수정과 전략 교체에는 30초 기한이 있습니다. 넘기면 「편집이 기한 30초를 넘김 — 반영 여부 확인 필요」로 `BOT_STATE_CONFLICT`입니다.

---

## 거래 시간 규칙의 설정에 저장된 형식 밖의 값

업그레이드 전에 거래 시간 규칙(`trading_hours`)의 설정을 확인하세요. 설정 검사가 형식 밖의 값을 거부합니다. 그런 값이 저장돼 있으면 업그레이드 뒤 그 계좌의 주문이 막히고 알림이 나갑니다. 계좌 규칙이면 `rule update trading_hours`로, 전략 규칙이면 `rule_change` 결재 한 번으로 그 항목을 다시 저장하면 풀립니다. 형식 밖의 값을 저장하는 `rule update`는 이제 실패합니다(종료 코드 1).

---

## 서버 실행 여부의 판정

`system start`·`system stop`·`update`와 서버가 멈춰 있어야 하는 구조 변경 명령은 서버가 실행 중인지를 PID 파일만이 아니라 서버가 쥔 실행 잠금(PID 파일 이름에 `.lock`을 붙인 파일, 기본 `run/ante.pid.lock`)으로 먼저 봅니다. 서버를 평소처럼 띄우고 멈출 때의 결과는 그대로이고, 아래 칸이 바뀝니다.

| 칸 | 전 | 뒤 |
|----|----|----|
| 죽은 서버가 남긴 PID 파일의 값이 CLI 자신의 PID와 같을 때의 `system start`·`update` | `ALREADY_RUNNING`·`UPDATE_SERVER_RUNNING` | 통과 |
| 같은 때의 `system stop` | CLI 자신에게 종료 시그널 | `PROCESS_NOT_FOUND`(종료 코드 1), PID 파일을 정리 |
| 서버가 실행 중이지만 PID 파일의 값이 CLI 자신의 PID이거나 죽은 PID일 때(다른 컨테이너에서 돌린 CLI 등)의 `system stop` | CLI 자신에게 종료 시그널을 보내거나 PID 파일을 지움 | 새 코드 `SERVER_PID_UNREACHABLE`(종료 코드 1). 시그널을 보내지 않고 PID 파일을 남긴다. 서버를 띄운 쪽에서 멈추세요 |
| 서버의 기동의 처음과 종료의 끝(PID 파일이 없거나 옛 값인 동안) | 실행 중이 아님 | 실행 중으로 본다: `system start`·`update`와 구조 변경은 거부. `system stop`은 PID 파일이 없으면 전과 같이 `PID_NOT_FOUND`(종료 코드 1)이고, 옛 값이 CLI 자신의 PID이거나 죽은 PID이면 위 칸의 `SERVER_PID_UNREACHABLE`. 종료를 기다리는 스크립트는 PID 파일이 사라지는 것이 아니라 프로세스가 끝나는 것을 기다리세요 |
| 잠금 파일을 열거나 걸 수 없을 때 | PID 파일만 보고 판정 | 거부(종료 코드 1). 문구에 잠금 파일의 경로가 있다 |

- 잠금 파일은 서버를 띄운 계정만 열 수 있고 서버가 끝나도 남습니다. 서버를 다른 계정으로 띄운 적이 있어 `Permission denied`로 거부되면, 서버가 멈춘 것을 확인하고 그 파일의 소유자를 서버와 CLI를 돌리는 계정으로 바꾸세요.
- v0.12.0 이하의 서버는 실행 잠금을 쥐지 않습니다. 업그레이드할 때는 먼저 그 버전의 `ante system stop`이나 서비스·컨테이너의 정지로 서버를 멈추고, 프로세스가 끝난 것을 확인한 뒤, 새 버전의 `update`와 구조 변경을 하세요.

---

## ✅ 바뀌지 않은 것

- **text 출력** — 위 실패 출력의 접두와 [`strategy info`의 text 출력 변경](#strategy-info의-text-출력-변경), [봇의 수명주기를 감독자가 맡은 뒤의 출력](#봇의-수명주기를-감독자가-맡은-뒤의-출력)에 적은 것을 빼고 그대로입니다.
- **종료 코드** — [`strategy info`의 text 출력 변경](#strategy-info의-text-출력-변경)에 적은 조건의 전략과 [봇의 수명주기를 감독자가 맡은 뒤의 출력](#봇의-수명주기를-감독자가-맡은-뒤의-출력)에서 성공과 실패가 바뀐 칸(이미 멈춘 봇의 `bot stop`, 에러인 봇의 `bot update` 등)과 [거래 시간 규칙의 설정에 저장된 형식 밖의 값](#거래-시간-규칙의-설정에-저장된-형식-밖의-값)과 [서버 실행 여부의 판정](#서버-실행-여부의-판정)에 적은 칸을 빼고 이 문서의 명령 모두 그대로입니다.
- **전부터 봉투였던 명령의 JSON** — 다음 명령은 전부터 `{"status": "ok", "message", "data"}`를 냈고 그대로입니다.
  - `account activate`·`create`·`delete`·`repair-timezone`·`suspend`
  - `approval approve`·`cancel`·`cancel-invalid`·`reject`·`reopen`·`request`·`review`
  - `bot create`·`remove`
  - `member reactivate`·`reset-password`·`revoke`·`set-emoji`·`suspend`
  - `report submit`
  - `strategy validate`(성공)
  - `system clear-halt`·`halt`·`stop`
  - `treasury allocate`·`deallocate`
  - 위 표에서 「전부터 봉투」로 적은 분기
- **`feed`·`init`·`update`** — 이 문서의 봉투 전환 대상이 아니며, 각자의 JSON을 직접 냅니다.
- **`system start`** — 자식 프로세스를 띄우기 전에 봉투를 한 번 직접 냅니다. JSON 모드에서는 자식의 출력을 stderr로 보냅니다. 자식의 종료 코드로 끝나고, Ctrl+C에서는 종료 코드 0으로 끝납니다. 모두 그대로입니다.
- **`signal connect`의 스트림** — stdin·stdout 위의 JSON Lines 스트림은 그대로입니다. 성공 봉투는 내지 않고, 연결 실패는 위와 같이 에러 봉투를 냅니다.
