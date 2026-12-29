# Ante CLI Execution

CLI 계약 레지스트리(`src/ante/contracts/cli_registry.py`)에 등록된 명령의 실행 분류와 IPC 명령을 정리한 문서입니다.

> 이 문서는 `scripts/generate_cli_execution.py`로 자동 생성됩니다. 직접 편집하지 말고 CLI 계약을 수정한 뒤 재생성하세요.

> 생성 명령: `PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_cli_execution.py`
> Check 명령: `PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_cli_execution.py --check`

- 명령: **97**개 (`bootstrap` **0** / `offline` **47** / `runtime_ipc` **41** / `cold_path` **5** / `long_running` **4**)

실행 분류의 뜻은 [cli/03-commands.md](../../specs/cli/03-commands.md)에, IPC 명령의 대상 서비스는 [IPC 명령](ipc-commands.md)에 있습니다. CLI 계약 레지스트리에 없는 명령은 이 표에 없습니다.

## 명령

| 명령 | 실행 분류 | IPC 명령 |
|---|---|---|
| `ante account activate` | `runtime_ipc` | `account.activate` |
| `ante account create` | `cold_path` | — |
| `ante account credentials` | `offline` | — |
| `ante account delete` | `cold_path` | — |
| `ante account info` | `offline` | — |
| `ante account list` | `offline` | — |
| `ante account repair-timezone` | `cold_path` | — |
| `ante account set-commission` | `cold_path` | — |
| `ante account set-credentials` | `cold_path` | — |
| `ante account suspend` | `runtime_ipc` | `account.suspend` |
| `ante approval approve` | `runtime_ipc` | `approval.approve` |
| `ante approval audit-types` | `offline` | — |
| `ante approval cancel` | `runtime_ipc` | `approval.cancel` |
| `ante approval cancel-invalid` | `runtime_ipc` | `approval.cancel_invalid` |
| `ante approval info` | `offline` | — |
| `ante approval list` | `offline` | — |
| `ante approval reject` | `runtime_ipc` | `approval.reject` |
| `ante approval reopen` | `runtime_ipc` | `approval.reopen` |
| `ante approval request` | `runtime_ipc` | `approval.request` |
| `ante approval review` | `offline` | — |
| `ante audit list` | `offline` | — |
| `ante backtest history` | `offline` | — |
| `ante backtest run` | `long_running` | — |
| `ante bot create` | `runtime_ipc` | `bot.create` |
| `ante bot info` | `runtime_ipc` | `bot.info` |
| `ante bot list` | `runtime_ipc` | `bot.list` |
| `ante bot logs` | `offline` | — |
| `ante bot positions` | `runtime_ipc` | `bot.positions` |
| `ante bot remove` | `runtime_ipc` | `bot.remove` |
| `ante bot signal-key` | `runtime_ipc` | `bot.signal_key` |
| `ante bot start` | `runtime_ipc` | `bot.start` |
| `ante bot status` | `runtime_ipc` | `bot.status` |
| `ante bot stop` | `runtime_ipc` | `bot.stop` |
| `ante bot update` | `runtime_ipc` | `bot.update` |
| `ante broker balance` | `runtime_ipc` | `broker.balance` |
| `ante broker order-history` | `runtime_ipc` | `broker.order_history` |
| `ante broker positions` | `runtime_ipc` | `broker.positions` |
| `ante broker reconcile` | `runtime_ipc` | `broker.reconcile` |
| `ante broker status` | `runtime_ipc` | `broker.status` |
| `ante config get` | `offline` | — |
| `ante config history` | `offline` | — |
| `ante config set` | `runtime_ipc` | `config.set` |
| `ante data delete` | `offline` | — |
| `ante data info` | `offline` | — |
| `ante data list` | `offline` | — |
| `ante data schema` | `offline` | — |
| `ante data storage` | `offline` | — |
| `ante data validate` | `offline` | — |
| `ante instrument import` | `offline` | — |
| `ante instrument list` | `offline` | — |
| `ante instrument search` | `offline` | — |
| `ante instrument sync` | `offline` | — |
| `ante member info` | `offline` | — |
| `ante member list` | `offline` | — |
| `ante member list-invalid-roles` | `offline` | — |
| `ante member reactivate` | `runtime_ipc` | `member.reactivate` |
| `ante member recover-token` | `runtime_ipc` | `member.recover_token` |
| `ante member regenerate-recovery-key` | `runtime_ipc` | `member.regenerate_recovery_key` |
| `ante member register` | `runtime_ipc` | `member.register` |
| `ante member reset-password` | `runtime_ipc` | `member.reset_password` |
| `ante member revoke` | `runtime_ipc` | `member.revoke` |
| `ante member rotate-token` | `runtime_ipc` | `member.rotate_token` |
| `ante member set-emoji` | `runtime_ipc` | `member.set_emoji` |
| `ante member suspend` | `runtime_ipc` | `member.suspend` |
| `ante member update-scopes` | `runtime_ipc` | `member.update_scopes` |
| `ante report list` | `offline` | — |
| `ante report performance` | `offline` | — |
| `ante report schema` | `offline` | — |
| `ante report submit` | `offline` | — |
| `ante report view` | `offline` | — |
| `ante rule info` | `offline` | — |
| `ante rule list` | `offline` | — |
| `ante rule update` | `runtime_ipc` | `rule.update` |
| `ante signal connect` | `long_running` | — |
| `ante strategy info` | `offline` | — |
| `ante strategy list` | `offline` | — |
| `ante strategy performance` | `offline` | — |
| `ante strategy set-status` | `runtime_ipc` | `strategy.set_status` |
| `ante strategy submit` | `offline` | — |
| `ante strategy summary` | `offline` | — |
| `ante strategy validate` | `offline` | — |
| `ante system clear-halt` | `runtime_ipc` | `system.clear_halt` |
| `ante system halt` | `runtime_ipc` | `system.halt` |
| `ante system start` | `long_running` | — |
| `ante system status` | `offline` | — |
| `ante system stop` | `long_running` | — |
| `ante trade info` | `offline` | — |
| `ante trade list` | `offline` | — |
| `ante treasury allocate` | `runtime_ipc` | `treasury.allocate` |
| `ante treasury budgets` | `offline` | — |
| `ante treasury deallocate` | `runtime_ipc` | `treasury.deallocate` |
| `ante treasury portfolio history` | `offline` | — |
| `ante treasury portfolio value` | `offline` | — |
| `ante treasury set-balance` | `runtime_ipc` | `treasury.set_balance` |
| `ante treasury snapshot` | `offline` | — |
| `ante treasury status` | `offline` | — |
| `ante treasury transactions` | `offline` | — |
