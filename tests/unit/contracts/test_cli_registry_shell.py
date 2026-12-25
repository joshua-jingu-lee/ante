"""CLI contract registry shell signature lock test (#1844).

본 모듈은 :mod:`ante.contracts.cli_registry` 의 dataclass / accessor / 빈
registry 시그니처를 **lock** 한다. 후속 PR (`#1846` account / `#1847`
remaining / `#1845`/`#1848` drift guard) 가 contract entry 를 등록하기
시작했을 때 dataclass 시그니처가 임의로 흔들리면 광범위 재작업이
필요하기 때문에, 본 PR 시점에서 시그니처를 명시 단언으로 박아둔다.

본 test 가 lock 하는 것:

* :class:`AuthContract` / :class:`OutputContract` /
  :class:`CliCommandContract` 의 필드 이름 집합과 순서.
* default 값 (``scopes`` 는 빈 frozenset, ``data_key`` 는 ``None``,
  ``ipc_command`` 는 ``None``).
* ``frozen=True`` dataclass 인지 (불변 instance 보장).
* :data:`ante.contracts.vocab.AuthMode` / :data:`ContractKind` Literal 의
  모든 값이 dataclass 에 받아들여진다.
* ``OutputContract`` 에 ``envelope`` 필드가 없고 ``EnvelopeForm`` 이 없다
  (#2773 — 값이 ``standard`` 하나만 남아 필드째 지웠다). 스트림은
  ``kind == "stream"`` 으로 표현되고 ``signal connect`` 가 그 계약이다.
* :data:`CLI_COMMAND_REGISTRY` 는 본 PR 시점 빈 dict, 두 accessor 가
  비어있다.
* :mod:`ante.contracts.cli_registry` 또는 :mod:`ante.contracts` import 가
  CLI command 실행 side effect 를 만들지 않는다.

scope 외 (deliberately not asserted): 실제 command entry 등록 여부는
`#1846` / `#1847` 의 책임이며, 본 test 는 빈 registry baseline 만 확인한다.
"""

from __future__ import annotations

import dataclasses
import os
import pathlib
import subprocess
import sys
import textwrap
import typing

import pytest

from ante.contracts import vocab
from ante.contracts.cli_registry import (
    CLI_COMMAND_REGISTRY,
    AuthContract,
    CliCommandContract,
    ExecutionClass,
    OutputContract,
    all_contracts,
    get_contract,
)
from ante.contracts.vocab import AuthMode, ContractKind

# ── dataclass field signature lock ─────────────────────────────────────────


def _field_map(cls: type) -> dict[str, dataclasses.Field]:
    return {f.name: f for f in dataclasses.fields(cls)}


def test_auth_contract_field_names_and_order() -> None:
    fields = dataclasses.fields(AuthContract)
    assert [f.name for f in fields] == ["mode", "scopes", "option_scopes"]


def test_auth_contract_is_frozen() -> None:
    assert AuthContract.__dataclass_params__.frozen is True


def test_auth_contract_scopes_default_is_empty_frozenset() -> None:
    # default 가 mutable factory 면 default_factory 호출 결과를 확인한다.
    instance = AuthContract(mode="public")
    assert instance.scopes == frozenset()
    assert isinstance(instance.scopes, frozenset)


def test_auth_contract_scope_set_is_immutable() -> None:
    instance = AuthContract(mode="scoped", scopes=frozenset({"a", "b"}))
    with pytest.raises(dataclasses.FrozenInstanceError):
        instance.mode = "public"  # type: ignore[misc]


def test_output_contract_field_names_and_order() -> None:
    fields = dataclasses.fields(OutputContract)
    assert [f.name for f in fields] == ["kind", "data_key"]


def test_output_contract_is_frozen() -> None:
    assert OutputContract.__dataclass_params__.frozen is True


def test_output_contract_defaults() -> None:
    instance = OutputContract(kind="envelope")
    assert instance.data_key is None


def test_cli_command_contract_field_names_and_order() -> None:
    fields = dataclasses.fields(CliCommandContract)
    assert [f.name for f in fields] == [
        "path",
        "auth",
        "output",
        "execution",
        "ipc_command",
    ]


def test_cli_command_contract_is_frozen() -> None:
    assert CliCommandContract.__dataclass_params__.frozen is True


def test_cli_command_contract_defaults() -> None:
    instance = CliCommandContract(
        path=("example",),
        auth=AuthContract(mode="public"),
        output=OutputContract(kind="envelope"),
        execution="offline",
    )
    assert instance.ipc_command is None


def test_cli_command_contract_execution_is_required() -> None:
    # ``execution`` 은 default 없음 (#1815 normative).
    field = _field_map(CliCommandContract)["execution"]
    assert field.default is dataclasses.MISSING
    assert field.default_factory is dataclasses.MISSING


# ── vocab alignment ────────────────────────────────────────────────────────


def _literal_values(literal_alias: object) -> tuple[object, ...]:
    """Literal alias 의 값들을 튜플로 반환한다."""
    return typing.get_args(literal_alias)


def test_auth_mode_literal_values_accepted_by_auth_contract() -> None:
    for value in _literal_values(AuthMode):
        instance = AuthContract(mode=value)  # type: ignore[arg-type]
        assert instance.mode == value


def test_contract_kind_literal_values_accepted_by_output_contract() -> None:
    for value in _literal_values(ContractKind):
        instance = OutputContract(kind=value)  # type: ignore[arg-type]
        assert instance.kind == value


def test_contract_kind_literal_values_are_envelope_and_stream() -> None:
    """``ContractKind`` 는 ``envelope``·``stream`` 두 값이다 (#2976)."""
    assert set(_literal_values(ContractKind)) == {"envelope", "stream"}


def test_execution_class_literal_values_match_spec() -> None:
    # docs/specs/cli/03-commands.md 의 5 모드와 1:1 정합 (external process 흡수).
    assert set(_literal_values(ExecutionClass)) == {
        "bootstrap",
        "offline",
        "runtime_ipc",
        "cold_path",
        "long_running",
    }


def test_envelope_form_is_gone() -> None:
    """``EnvelopeForm`` 과 ``raw_legacy`` 값이 어휘에 없다 (#2773)."""
    assert not hasattr(vocab, "EnvelopeForm")
    assert "raw_legacy" not in _literal_values(ContractKind)


def test_signal_connect_contract_is_stream() -> None:
    """``signal connect`` 의 계약은 ``kind == "stream"`` 이다 (#2773)."""
    contract = get_contract(("signal", "connect"))
    assert contract is not None
    assert contract.output.kind == "stream"


def test_stream_contracts_are_exactly_signal_connect() -> None:
    """``kind == "stream"`` 인 계약은 ``signal connect`` 하나뿐이다 (#2773)."""
    streams = {p for p, c in CLI_COMMAND_REGISTRY.items() if c.output.kind == "stream"}
    assert streams == {("signal", "connect")}


# ── registry baseline (account migration, #1846) ──────────────────────────
#
# #1844 시점에는 ``CLI_COMMAND_REGISTRY`` 가 빈 dict 라는 baseline 단언이
# 박혀 있었다 (``test_empty_registry_baseline`` / ``test_all_contracts_
# baseline_is_empty``). #1846 가 account 9 entries 를 등록하면서 그
# deferred lock 은 자연스럽게 종료되었다 — 본 PR 가 두 baseline 단언을
# 제거했다. 이후의 invariant 는 "registry 가 plain mutable dict 이고
# accessor 가 일관 동작한다" 만 lock 한다. 미등록 leaf FAIL 은 `#1848`
# 의 책임이다.


def test_get_contract_returns_none_when_missing() -> None:
    """미등록 path 는 ``None`` 을 반환한다 (등록된 17 도메인 외).

    등록 도메인: account / member / bot / approval / treasury / strategy /
    data / report / broker / system / instrument / config / rule / trade /
    backtest / audit / signal. #1847 sub-PR 9 (final) 로 sweep 완료.
    """
    # nonexistent path 는 항상 ``None``.
    assert get_contract(("nonexistent",)) is None
    # 등록 도메인 외 임의 path 도 ``None``.
    assert get_contract(("nonexistent", "subcmd")) is None


def test_registry_is_mutable_dict() -> None:
    """후속 PR (`#1847`) 가 in-place 등록할 수 있도록 plain dict 다."""
    assert isinstance(CLI_COMMAND_REGISTRY, dict)


def test_account_entries_registered_after_1846() -> None:
    """#1846 가 account 9 leaf entry 를 등록했음을 lock 한다.

    본 단언은 #1846 가 account migration 을 완료한 시점부터 lock 된다.
    9 entry 의 정확한 ``OutputContract`` / ``AuthContract`` 정합 검증은
    :mod:`tests.unit.contracts.test_cli_registry_auth_drift` (Family B) 와
    :mod:`tests.unit.test_account_cli` 의 ``TestAccountOutputBytes`` 가 책임진다.
    """
    expected_account_paths = {
        ("account", "list"),
        ("account", "info"),
        ("account", "credentials"),
        ("account", "create"),
        ("account", "set-credentials"),
        ("account", "delete"),
        ("account", "repair-timezone"),
        ("account", "suspend"),
        ("account", "activate"),
    }
    registered = set(CLI_COMMAND_REGISTRY.keys())
    assert expected_account_paths.issubset(registered), (
        f"account 9 entry 가 모두 등록되어야 한다 (#1846). "
        f"누락: {sorted(expected_account_paths - registered)}"
    )


def test_member_entries_registered_after_1847_sub_pr_1() -> None:
    """#1847 sub-PR 1 가 member 13 leaf entry 를 등록했음을 lock 한다.

    본 단언은 #1847 sub-PR 1 가 member migration 을 완료한 시점부터
    lock 된다. 13 entry 의 정확한 ``OutputContract`` / ``AuthContract``
    정합 검증은 :mod:`tests.unit.contracts.test_cli_registry_auth_drift`
    (Family A/B/C) 와 :mod:`tests.unit.test_member_cli_output_bytes`
    가 책임진다.
    """
    expected_member_paths = {
        ("member", "list"),
        ("member", "info"),
        ("member", "list-invalid-roles"),
        ("member", "register"),
        ("member", "set-emoji"),
        ("member", "update-scopes"),
        ("member", "suspend"),
        ("member", "reactivate"),
        ("member", "revoke"),
        ("member", "rotate-token"),
        ("member", "reset-password"),
        ("member", "regenerate-recovery-key"),
        ("member", "recover-token"),
    }
    registered = set(CLI_COMMAND_REGISTRY.keys())
    assert expected_member_paths.issubset(registered), (
        f"member 13 entry 가 모두 등록되어야 한다 (#1847 sub-PR 1). "
        f"누락: {sorted(expected_member_paths - registered)}"
    )


def test_bot_entries_registered_after_1847_sub_pr_2() -> None:
    """#1847 sub-PR 2 가 bot 11 leaf entry 를 등록했음을 lock 한다.

    본 단언은 #1847 sub-PR 2 가 bot migration 을 완료한 시점부터
    lock 된다. 11 entry 의 정확한 ``OutputContract`` / ``AuthContract``
    정합 검증은 :mod:`tests.unit.contracts.test_cli_registry_auth_drift`
    (Family B) 와 :mod:`tests.unit.test_bot_cli_output_bytes` 가
    책임진다.
    """
    expected_bot_paths = {
        ("bot", "list"),
        ("bot", "info"),
        ("bot", "create"),
        ("bot", "remove"),
        ("bot", "signal-key"),
        ("bot", "positions"),
        ("bot", "update"),
        ("bot", "logs"),
        ("bot", "start"),
        ("bot", "stop"),
        ("bot", "status"),
    }
    registered = set(CLI_COMMAND_REGISTRY.keys())
    assert expected_bot_paths.issubset(registered), (
        f"bot 11 entry 가 모두 등록되어야 한다 (#1847 sub-PR 2). "
        f"누락: {sorted(expected_bot_paths - registered)}"
    )


def test_approval_entries_registered_after_1847_sub_pr_3() -> None:
    """#1847 sub-PR 3 가 approval 10 leaf entry 를 등록했음을 lock 한다.

    본 단언은 #1847 sub-PR 3 가 approval migration 을 완료한 시점부터
    lock 된다. 10 entry 의 정확한 ``OutputContract`` / ``AuthContract``
    정합 검증은 :mod:`tests.unit.contracts.test_cli_registry_auth_drift`
    (Family B) 와 :mod:`tests.unit.test_approval_cli_output_bytes` 가
    책임진다.
    """
    expected_approval_paths = {
        ("approval", "list"),
        ("approval", "info"),
        ("approval", "review"),
        ("approval", "audit-types"),
        ("approval", "request"),
        ("approval", "reopen"),
        ("approval", "cancel"),
        ("approval", "approve"),
        ("approval", "reject"),
        ("approval", "cancel-invalid"),
    }
    registered = set(CLI_COMMAND_REGISTRY.keys())
    assert expected_approval_paths.issubset(registered), (
        f"approval 10 entry 가 모두 등록되어야 한다 (#1847 sub-PR 3). "
        f"누락: {sorted(expected_approval_paths - registered)}"
    )


def test_treasury_entries_registered_after_1847_sub_pr_4() -> None:
    """#1847 sub-PR 4 가 treasury 9 leaf entry 를 등록했음을 lock 한다.

    본 단언은 #1847 sub-PR 4 가 treasury migration 을 완료한 시점부터
    lock 된다. 9 entry 의 정확한 ``OutputContract`` / ``AuthContract``
    정합 검증은 :mod:`tests.unit.contracts.test_cli_registry_auth_drift`
    (Family B) 와 :mod:`tests.unit.test_treasury_cli_output_bytes` 가
    책임진다.

    이슈 #1847 본문은 treasury "8 leaf" 로 추정했지만 실측 Click leaf
    iterator 는 9 leaf 를 반환한다 (Click subgroup ``treasury portfolio``
    아래 ``value`` / ``history`` 두 leaf 가 별도로 존재하고, spec
    ``docs/specs/cli/03-commands.md`` §`ante treasury` — 자금 관리
    의 시그니처도 두 줄로 따로 적는다).
    본 test 는 9 leaf 모두를 단언한다.
    """
    expected_treasury_paths = {
        ("treasury", "status"),
        ("treasury", "transactions"),
        ("treasury", "budgets"),
        ("treasury", "set-balance"),
        ("treasury", "allocate"),
        ("treasury", "deallocate"),
        ("treasury", "snapshot"),
        ("treasury", "portfolio", "value"),
        ("treasury", "portfolio", "history"),
    }
    registered = set(CLI_COMMAND_REGISTRY.keys())
    assert expected_treasury_paths.issubset(registered), (
        f"treasury 9 entry 가 모두 등록되어야 한다 (#1847 sub-PR 4). "
        f"누락: {sorted(expected_treasury_paths - registered)}"
    )


def test_strategy_entries_registered_after_1847_sub_pr_5() -> None:
    """#1847 sub-PR 5 가 strategy 7 leaf entry 를 등록했음을 lock 한다.

    본 단언은 #1847 sub-PR 5 가 strategy migration 을 완료한 시점부터
    lock 된다. 7 entry 의 정확한 ``OutputContract`` / ``AuthContract``
    정합 검증은 :mod:`tests.unit.contracts.test_cli_registry_auth_drift`
    (Family B) 와 :mod:`tests.unit.test_strategy_cli_output_bytes` 가
    책임진다.
    """
    expected_strategy_paths = {
        ("strategy", "validate"),
        ("strategy", "submit"),
        ("strategy", "list"),
        ("strategy", "info"),
        ("strategy", "performance"),
        ("strategy", "set-status"),
        ("strategy", "summary"),
    }
    registered = set(CLI_COMMAND_REGISTRY.keys())
    assert expected_strategy_paths.issubset(registered), (
        f"strategy 7 entry 가 모두 등록되어야 한다 (#1847 sub-PR 5). "
        f"누락: {sorted(expected_strategy_paths - registered)}"
    )


def test_data_entries_registered_after_1847_sub_pr_6() -> None:
    """#1847 sub-PR 6 가 data 6 leaf entry 를 등록했음을 lock 한다.

    본 단언은 #1847 sub-PR 6 가 data migration 을 완료한 시점부터
    lock 된다. 6 entry 의 정확한 ``OutputContract`` / ``AuthContract``
    정합 검증은 :mod:`tests.unit.contracts.test_cli_registry_auth_drift`
    (Family B) 와 :mod:`tests.unit.test_data_cli_output_bytes` 가
    책임진다.

    spec (``docs/specs/cli/03-commands.md`` §`ante data` — 데이터 관리) 과
    생성 문서 ``docs/architecture/generated/cli-execution.md`` 은 6 leaf
    (``list`` / ``info`` / ``delete`` / ``schema`` / ``storage`` /
    ``validate``) 를 모두 적고, Click subgroup
    iteration 도 6 leaf 를 반환한다. registry 는 canonical Click tree
    (leaf coverage helper SSOT) 기준이므로 6 entries 를 모두 등록한다.
    """
    expected_data_paths = {
        ("data", "list"),
        ("data", "info"),
        ("data", "delete"),
        ("data", "schema"),
        ("data", "storage"),
        ("data", "validate"),
    }
    registered = set(CLI_COMMAND_REGISTRY.keys())
    assert expected_data_paths.issubset(registered), (
        f"data 6 entry 가 모두 등록되어야 한다 (#1847 sub-PR 6). "
        f"누락: {sorted(expected_data_paths - registered)}"
    )


def test_report_entries_registered_after_1847_sub_pr_6() -> None:
    """#1847 sub-PR 6 가 report 5 leaf entry 를 등록했음을 lock 한다.

    본 단언은 #1847 sub-PR 6 가 report migration 을 완료한 시점부터
    lock 된다. 5 entry 의 정확한 ``OutputContract`` / ``AuthContract``
    정합 검증은 :mod:`tests.unit.contracts.test_cli_registry_auth_drift`
    (Family B) 와 :mod:`tests.unit.test_report_cli_output_bytes` 가
    책임진다.
    """
    expected_report_paths = {
        ("report", "schema"),
        ("report", "submit"),
        ("report", "list"),
        ("report", "performance"),
        ("report", "view"),
    }
    registered = set(CLI_COMMAND_REGISTRY.keys())
    assert expected_report_paths.issubset(registered), (
        f"report 5 entry 가 모두 등록되어야 한다 (#1847 sub-PR 6). "
        f"누락: {sorted(expected_report_paths - registered)}"
    )


def test_broker_entries_registered_after_1847_sub_pr_7() -> None:
    """#1847 sub-PR 7 가 broker 4 leaf entry 를 등록했음을 lock 한다.

    본 단언은 #1847 sub-PR 7 가 broker migration 을 완료한 시점부터
    lock 된다. 4 entry 의 정확한 ``OutputContract`` / ``AuthContract``
    정합 검증은 :mod:`tests.unit.contracts.test_cli_registry_auth_drift`
    (Family B) 와 :mod:`tests.unit.test_broker_cli_output_bytes` 가
    책임진다.
    """
    expected_broker_paths = {
        ("broker", "status"),
        ("broker", "balance"),
        ("broker", "positions"),
        ("broker", "reconcile"),
    }
    registered = set(CLI_COMMAND_REGISTRY.keys())
    assert expected_broker_paths.issubset(registered), (
        f"broker 4 entry 가 모두 등록되어야 한다 (#1847 sub-PR 7). "
        f"누락: {sorted(expected_broker_paths - registered)}"
    )


def test_system_entries_registered_after_1847_sub_pr_7() -> None:
    """#1847 sub-PR 7 가 system 5 leaf entry 를 등록했음을 lock 한다.

    본 단언은 #1847 sub-PR 7 가 system migration 을 완료한 시점부터
    lock 된다. 5 entry 의 정확한 ``OutputContract`` / ``AuthContract``
    정합 검증은 :mod:`tests.unit.contracts.test_cli_registry_auth_drift`
    (Family B) 와 :mod:`tests.unit.test_system_cli_output_bytes` 가
    책임진다.

    ``start`` / ``stop`` 은 CLI 프로세스 경계를 넘는 작업이라
    ``ExecutionClass`` 의 ``"long_running"`` 이다 (#1815 5 값 결정). 명령마다의
    분류는 생성 문서 ``docs/architecture/generated/cli-execution.md`` 에 있다.
    """
    expected_system_paths = {
        ("system", "start"),
        ("system", "stop"),
        ("system", "status"),
        ("system", "halt"),
        ("system", "clear-halt"),
    }
    registered = set(CLI_COMMAND_REGISTRY.keys())
    assert expected_system_paths.issubset(registered), (
        f"system 5 entry 가 모두 등록되어야 한다 (#1847 sub-PR 7). "
        f"누락: {sorted(expected_system_paths - registered)}"
    )


def test_instrument_entries_registered_after_1847_sub_pr_8() -> None:
    """#1847 sub-PR 8 가 instrument 4 leaf entry 를 등록했음을 lock 한다.

    본 단언은 #1847 sub-PR 8 가 instrument migration 을 완료한 시점부터
    lock 된다. 4 entry 의 정확한 ``OutputContract`` / ``AuthContract``
    정합 검증은 :mod:`tests.unit.contracts.test_cli_registry_auth_drift`
    (Family B) 와 :mod:`tests.unit.test_instrument_cli_output_bytes`
    가 책임진다.
    """
    expected_instrument_paths = {
        ("instrument", "list"),
        ("instrument", "sync"),
        ("instrument", "search"),
        ("instrument", "import"),
    }
    registered = set(CLI_COMMAND_REGISTRY.keys())
    assert expected_instrument_paths.issubset(registered), (
        f"instrument 4 entry 가 모두 등록되어야 한다 (#1847 sub-PR 8). "
        f"누락: {sorted(expected_instrument_paths - registered)}"
    )


def test_config_entries_registered_after_1847_sub_pr_8() -> None:
    """#1847 sub-PR 8 가 config 3 leaf entry 를 등록했음을 lock 한다.

    본 단언은 #1847 sub-PR 8 가 config migration 을 완료한 시점부터
    lock 된다. 3 entry 의 정확한 ``OutputContract`` / ``AuthContract``
    정합 검증은 :mod:`tests.unit.contracts.test_cli_registry_auth_drift`
    (Family B) 와 :mod:`tests.unit.test_config_cli_output_bytes` 가
    책임진다.
    """
    expected_config_paths = {
        ("config", "get"),
        ("config", "set"),
        ("config", "history"),
    }
    registered = set(CLI_COMMAND_REGISTRY.keys())
    assert expected_config_paths.issubset(registered), (
        f"config 3 entry 가 모두 등록되어야 한다 (#1847 sub-PR 8). "
        f"누락: {sorted(expected_config_paths - registered)}"
    )


def test_rule_entries_registered_after_1847_sub_pr_8() -> None:
    """#1847 sub-PR 8 가 rule 3 leaf entry 를 등록했음을 lock 한다.

    본 단언은 #1847 sub-PR 8 가 rule migration 을 완료한 시점부터
    lock 된다. 3 entry 의 정확한 ``OutputContract`` / ``AuthContract``
    정합 검증은 :mod:`tests.unit.contracts.test_cli_registry_auth_drift`
    (Family B) 와 :mod:`tests.unit.test_rule_cli_output_bytes` 가
    책임진다.
    """
    expected_rule_paths = {
        ("rule", "list"),
        ("rule", "info"),
        ("rule", "update"),
    }
    registered = set(CLI_COMMAND_REGISTRY.keys())
    assert expected_rule_paths.issubset(registered), (
        f"rule 3 entry 가 모두 등록되어야 한다 (#1847 sub-PR 8). "
        f"누락: {sorted(expected_rule_paths - registered)}"
    )


def test_trade_entries_registered_after_1847_sub_pr_9() -> None:
    """#1847 sub-PR 9 (final) 가 trade 2 leaf entry 를 등록했음을 lock 한다.

    본 단언은 #1847 sub-PR 9 가 trade migration 을 완료한 시점부터
    lock 된다. 2 entry 의 정확한 ``OutputContract`` / ``AuthContract``
    정합 검증은 :mod:`tests.unit.contracts.test_cli_registry_auth_drift`
    (Family B) 와 :mod:`tests.unit.test_trade_cli_output_bytes` 가
    책임진다.
    """
    expected_trade_paths = {
        ("trade", "list"),
        ("trade", "info"),
    }
    registered = set(CLI_COMMAND_REGISTRY.keys())
    assert expected_trade_paths.issubset(registered), (
        f"trade 2 entry 가 모두 등록되어야 한다 (#1847 sub-PR 9). "
        f"누락: {sorted(expected_trade_paths - registered)}"
    )


def test_backtest_entries_registered_after_1847_sub_pr_9() -> None:
    """#1847 sub-PR 9 (final) 가 backtest 2 leaf entry 를 등록했음을 lock 한다.

    본 단언은 #1847 sub-PR 9 가 backtest migration 을 완료한 시점부터
    lock 된다. 2 entry 의 정확한 ``OutputContract`` / ``AuthContract``
    정합 검증은 :mod:`tests.unit.contracts.test_cli_registry_auth_drift`
    (Family B) 와 :mod:`tests.unit.test_backtest_cli_output_bytes` 가
    책임진다.
    """
    expected_backtest_paths = {
        ("backtest", "run"),
        ("backtest", "history"),
    }
    registered = set(CLI_COMMAND_REGISTRY.keys())
    assert expected_backtest_paths.issubset(registered), (
        f"backtest 2 entry 가 모두 등록되어야 한다 (#1847 sub-PR 9). "
        f"누락: {sorted(expected_backtest_paths - registered)}"
    )


def test_audit_entries_registered_after_1847_sub_pr_9() -> None:
    """#1847 sub-PR 9 (final) 가 audit 1 leaf entry 를 등록했음을 lock 한다.

    본 단언은 #1847 sub-PR 9 가 audit migration 을 완료한 시점부터
    lock 된다. 1 entry 의 정확한 ``OutputContract`` / ``AuthContract``
    정합 검증은 :mod:`tests.unit.contracts.test_cli_registry_auth_drift`
    (Family B) 와 :mod:`tests.unit.test_audit_cli_output_bytes` 가
    책임진다.
    """
    expected_audit_paths = {
        ("audit", "list"),
    }
    registered = set(CLI_COMMAND_REGISTRY.keys())
    assert expected_audit_paths.issubset(registered), (
        f"audit 1 entry 가 모두 등록되어야 한다 (#1847 sub-PR 9). "
        f"누락: {sorted(expected_audit_paths - registered)}"
    )


def test_signal_entries_registered_after_1847_sub_pr_9() -> None:
    """#1847 sub-PR 9 (final) 가 signal 1 leaf entry 를 등록했음을 lock 한다.

    본 단언은 #1847 sub-PR 9 가 signal migration 을 완료한 시점부터
    lock 된다. 1 entry 의 정확한 ``OutputContract`` / ``AuthContract``
    정합 검증은 :mod:`tests.unit.contracts.test_cli_registry_auth_drift`
    (Family B) 와 :func:`test_signal_connect_contract_is_stream` 이
    책임진다.
    """
    expected_signal_paths = {
        ("signal", "connect"),
    }
    registered = set(CLI_COMMAND_REGISTRY.keys())
    assert expected_signal_paths.issubset(registered), (
        f"signal 1 entry 가 모두 등록되어야 한다 (#1847 sub-PR 9). "
        f"누락: {sorted(expected_signal_paths - registered)}"
    )


# ── registry 내부 정합 ─────────────────────────────────────────────────────


def test_non_scoped_entries_have_no_scopes() -> None:
    """``auth.mode`` 가 ``"scoped"`` 가 아닌 모든 항목은 scope 가 비어 있다."""
    non_scoped = {
        path: contract
        for path, contract in CLI_COMMAND_REGISTRY.items()
        if contract.auth.mode != "scoped"
    }
    assert len(non_scoped) > 0

    with_scopes = {
        path: sorted(contract.auth.scopes)
        for path, contract in non_scoped.items()
        if contract.auth.scopes
    }
    assert with_scopes == {}


def test_non_runtime_ipc_entries_have_no_ipc_command() -> None:
    """``execution`` 이 ``"runtime_ipc"`` 가 아닌 항목은 ``ipc_command`` 가 없다."""
    non_ipc = {
        path: contract
        for path, contract in CLI_COMMAND_REGISTRY.items()
        if contract.execution != "runtime_ipc"
    }
    assert len(non_ipc) > 0

    with_ipc_command = {
        path: (contract.execution, contract.ipc_command)
        for path, contract in non_ipc.items()
        if contract.ipc_command is not None
    }
    assert with_ipc_command == {}


# ── alias re-export from package __init__ ─────────────────────────────────


def test_package_reexports_registry_symbols() -> None:
    from ante import contracts

    assert contracts.AuthContract is AuthContract
    assert contracts.OutputContract is OutputContract
    assert contracts.CliCommandContract is CliCommandContract
    assert contracts.CLI_COMMAND_REGISTRY is CLI_COMMAND_REGISTRY
    assert contracts.get_contract is get_contract
    assert contracts.all_contracts is all_contracts


# ── import side effect lock ───────────────────────────────────────────────


def _repo_root() -> pathlib.Path:
    """현재 test 파일 기준 repo root (=src 부모)."""
    # tests/unit/contracts/test_cli_registry_shell.py → parents[3] = repo root.
    return pathlib.Path(__file__).resolve().parents[3]


def _run_import_probe(target_import: str) -> subprocess.CompletedProcess[str]:
    """별도 Python subprocess 에서 ``target_import`` 를 수행하고
    ``ante.cli`` 트리 leak 여부를 검증하는 probe 를 실행한다.

    Refs #1909: 본 probe 를 in-process 로 수행하면 ``del sys.modules[...]`` →
    module re-import 가 Click callback 의 ``__globals__`` 와 ``sys.modules``
    사이 inconsistency 를 만들어 같은 worker 의 후속 CLI test (``patch(...)``
    target) 를 self-block 한다. process boundary 로 봉인하여 sys.modules
    pollution 을 차단한다.
    """
    script = textwrap.dedent(f"""
        import sys
        import {target_import}  # noqa: F401  -- side effect probe

        loaded = sorted(
            n for n in sys.modules
            if n == "ante.cli" or n.startswith("ante.cli.")
        )
        if loaded:
            print("LEAKED:", loaded)
            sys.exit(1)
    """)
    src_path = str(_repo_root() / "src")
    env = {**os.environ, "PYTHONPATH": src_path}
    return subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def test_cli_registry_import_does_not_load_cli_main() -> None:
    """registry import 만으로 ``ante.cli.main`` (Click root) 이 import 되지 않는다.

    Click root import 는 모든 command module 의 ``import`` 및 그에 따른 IO /
    env access / configuration 로딩을 트리거할 수 있다. registry shell 은
    순수 dataclass + 빈 dict 이므로 어떤 CLI 모듈도 끌어오면 안 된다.

    Refs #1909: subprocess isolation 으로 sys.modules pollution 을 차단한다.
    """
    result = _run_import_probe("ante.contracts.cli_registry")
    assert result.returncode == 0, (
        "ante.contracts.cli_registry import 가 ante.cli 트리를 끌어왔다.\n"
        f"stdout={result.stdout}\nstderr={result.stderr}"
    )


def test_contracts_package_import_does_not_load_cli_main() -> None:
    """``from ante import contracts`` 만으로 ``ante.cli.main`` 이 import 되지 않는다.

    Refs #1909: subprocess isolation 으로 sys.modules pollution 을 차단한다.
    """
    result = _run_import_probe("ante.contracts")
    assert result.returncode == 0, (
        "ante.contracts import 가 ante.cli 트리를 끌어왔다.\n"
        f"stdout={result.stdout}\nstderr={result.stderr}"
    )
