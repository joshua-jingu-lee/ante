"""Account broker_type별 default rule 해석 helper."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ante.account.presets import BROKER_PRESETS

if TYPE_CHECKING:
    from ante.account.models import Account


def resolve_effective_rules(
    account: Account,
    stored_rules: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Account broker_type별 default + stored explicit override를 merge.

    정책:

    - ``stored_rules``에 ``type``이 같은 항목이 있으면 그것이 default를
      override한다 (``enabled: false``로 비활성화 포함).
    - ``stored_rules``에 default ``type``이 없으면 default를 effective에
      추가한다.
    - ``stored_rules``의 추가 항목(custom rule)은 그대로 유지한다.
    """
    preset = BROKER_PRESETS.get(account.broker_type)
    default_types = preset.default_rule_types if preset is not None else ()
    overrides = stored_rules or []
    override_types = {r.get("type") for r in overrides if isinstance(r, dict)}
    result: list[dict[str, Any]] = [
        {"type": rule_type, "enabled": True}
        for rule_type in default_types
        if rule_type not in override_types
    ]
    result.extend(overrides)
    return result
