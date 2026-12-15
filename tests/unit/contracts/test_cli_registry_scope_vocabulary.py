"""CLI 계약 레지스트리의 scope ↔ ``SCOPE_VOCABULARY`` 정합 (#3623).

명령의 인증 계약이 요구하는 scope는 모두 어휘에 있어야 하고, 어휘에서 명령이
쓰는 scope를 뺀 나머지는 정확히 어느 명령도 요구하지 않는 둘이어야 한다.
"""

from __future__ import annotations

from ante.contracts.cli_registry import all_contracts
from ante.member.scopes import SCOPE_VOCABULARY

_UNUSED_BY_COMMANDS = frozenset({"member:admin", "notification:read"})


def _command_scopes() -> frozenset[str]:
    scopes: set[str] = set()
    for contract in all_contracts():
        scopes.update(contract.auth.scopes)
        for _, option_scopes in contract.auth.option_scopes:
            scopes.update(option_scopes)
    assert scopes, "CLI 계약 레지스트리에서 scope를 하나도 찾지 못했습니다."
    return frozenset(scopes)


def test_command_scopes_within_vocabulary() -> None:
    """모든 인증 계약의 scope가 ``SCOPE_VOCABULARY`` 에 있고, 나머지는 정확히 둘이다."""
    command_scopes = _command_scopes()
    unknown = command_scopes - SCOPE_VOCABULARY
    assert not unknown, f"SCOPE_VOCABULARY 에 없는 명령의 scope: {sorted(unknown)}"
    assert SCOPE_VOCABULARY - command_scopes == _UNUSED_BY_COMMANDS
