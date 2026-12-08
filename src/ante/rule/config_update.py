"""Rule configuration update helpers shared by CLI and IPC."""

from __future__ import annotations

import asyncio
import logging
import weakref
from collections.abc import Callable
from typing import Any

from ante.eventbus.events import NotificationEvent

logger = logging.getLogger(__name__)

_ACCOUNT_RULES_KEY_PREFIX = "accounts."
_ACCOUNT_RULES_KEY_SUFFIX = ".rules"
_STRATEGY_RULES_KEY_SUFFIX = ".strategy_rules"
RULE_ITEM_KEYS: frozenset[str] = frozenset({"type", "id", "enabled"})
_ACCOUNT_LOCKS: weakref.WeakKeyDictionary[Any, dict[str, asyncio.Lock]] = (
    weakref.WeakKeyDictionary()
)
_STRATEGY_LOCKS: weakref.WeakKeyDictionary[Any, dict[str, asyncio.Lock]] = (
    weakref.WeakKeyDictionary()
)


def _account_lock(dynamic_config: Any, account_id: str) -> asyncio.Lock:
    """Return the per-account update lock owned by ``dynamic_config``."""
    locks = _ACCOUNT_LOCKS.setdefault(dynamic_config, {})
    return locks.setdefault(account_id, asyncio.Lock())


def account_rules_config_key(account_id: str) -> str:
    """Return the dynamic config key for account-scoped stored rules."""
    return f"{_ACCOUNT_RULES_KEY_PREFIX}{account_id}{_ACCOUNT_RULES_KEY_SUFFIX}"


def is_account_rules_config_key(key: str) -> bool:
    """Return whether ``key`` has the ``accounts.<account_id>.rules`` shape."""
    return (
        key.startswith(_ACCOUNT_RULES_KEY_PREFIX)
        and key.endswith(_ACCOUNT_RULES_KEY_SUFFIX)
        and len(key) >= len(_ACCOUNT_RULES_KEY_PREFIX) + len(_ACCOUNT_RULES_KEY_SUFFIX)
    )


def strategy_rules_config_key(account_id: str) -> str:
    """Return the dynamic config key for account-scoped stored strategy rules."""
    return f"{_ACCOUNT_RULES_KEY_PREFIX}{account_id}{_STRATEGY_RULES_KEY_SUFFIX}"


def is_strategy_rules_config_key(key: str) -> bool:
    """Return whether ``key`` has the ``accounts.<id>.strategy_rules`` shape."""
    return (
        key.startswith(_ACCOUNT_RULES_KEY_PREFIX)
        and key.endswith(_STRATEGY_RULES_KEY_SUFFIX)
        and len(key) >= len(_ACCOUNT_RULES_KEY_PREFIX) + len(_STRATEGY_RULES_KEY_SUFFIX)
    )


def rule_config_to_item(cfg: dict[str, Any]) -> dict[str, Any]:
    """Convert a stored rule config dict to the public rule item shape."""
    params = {k: v for k, v in cfg.items() if k not in RULE_ITEM_KEYS}
    return {
        "type": cfg.get("type", ""),
        "enabled": cfg.get("enabled", True),
        "params": params,
    }


def item_to_rule_config(
    rule_type: str, enabled: bool, params: dict[str, Any]
) -> dict[str, Any]:
    """Convert a public rule item shape to the stored rule config dict."""
    cfg: dict[str, Any] = {"type": rule_type, "enabled": enabled}
    cfg.update(params)
    return cfg


def _reject_rule_item_keys(params: dict[str, Any]) -> None:
    """Reject params that would overwrite the rule item's own keys."""
    reserved = sorted(params.keys() & RULE_ITEM_KEYS)
    if reserved:
        raise ValueError(
            "params에 규칙 항목 key를 줄 수 없습니다: "
            f"{', '.join(repr(k) for k in reserved)}. "
            "규칙 종류는 명령의 인자(rule_type)로, 켜고 끄기는 "
            "--enabled/--disabled(IPC enabled)로 지정합니다. id는 바꿀 수 없습니다."
        )


def _priority_errors(params: dict[str, Any]) -> list[str]:
    """Return the error for a non-integer ``priority`` param."""
    if "priority" not in params:
        return []
    value = params["priority"]
    if isinstance(value, int) and not isinstance(value, bool):
        return []
    return ["priority must be an integer"]


def _is_unbuildable(index: int, item: Any, create_rule: Callable[..., Any]) -> bool:
    """Return whether a stored dict item cannot be built or has a bad priority."""
    try:
        create_rule(item)
    except Exception:
        rule_type = item.get("type")
        logger.debug(
            "저장된 규칙 항목을 규칙으로 만들 수 없다고 판정: "
            "stored_index=%d, rule_type=%s",
            index,
            rule_type if isinstance(rule_type, str) else None,
            exc_info=True,
        )
        return True
    if "priority" not in item:
        return False
    return not isinstance(item["priority"], (int, float))


def _is_unwritable(
    index: int, item: Any, is_first: bool, create_rule: Callable[..., Any]
) -> bool:
    """Return whether a stored dict item blocks and ``rule update`` cannot fix it."""
    if is_first:
        return False
    return _is_unbuildable(index, item, create_rule)


def _drop_unwritable_items(
    raw_rules: list[Any], create_rule: Callable[..., Any], registered: dict[str, Any]
) -> tuple[list[Any], list[tuple[int, Any]]]:
    """Split stored items into kept items and dropped ``(index, item)`` pairs."""
    kept: list[Any] = []
    dropped: list[tuple[int, Any]] = []
    seen_types: set[Any] = set()
    for index, item in enumerate(raw_rules):
        if not isinstance(item, dict):
            dropped.append((index, item))
            continue
        rule_type = item.get("type")
        try:
            is_first = rule_type not in seen_types
        except TypeError:
            dropped.append((index, item))
            continue
        seen_types.add(rule_type)
        is_first = is_first and rule_type in registered
        if _is_unwritable(index, item, is_first, create_rule):
            dropped.append((index, item))
            continue
        kept.append(item)
    return kept, dropped


def _describe_dropped(dropped: list[tuple[int, Any]]) -> str:
    """Describe dropped items by position and type names only, never values."""
    parts = []
    for index, item in dropped:
        field = item.get("type") if isinstance(item, dict) else None
        type_name = type(field).__name__ if isinstance(item, dict) else "-"
        rule_type = field if isinstance(field, str) else None
        parts.append(
            f"stored_index={index} item={type(item).__name__} type={type_name} "
            f"rule_type={rule_type}"
        )
    return "; ".join(parts)


def _dropped_summary(dropped: list[tuple[int, Any]]) -> list[dict[str, Any]]:
    """Return dropped items as stored positions and string type names, never values."""
    summary: list[dict[str, Any]] = []
    for index, item in dropped:
        field = item.get("type") if isinstance(item, dict) else None
        rule_type = field if isinstance(field, str) else None
        summary.append({"stored_index": index, "rule_type": rule_type})
    return summary


async def _report_dropped(
    account_id: str, key: str, dropped: list[tuple[int, Any]], eventbus: Any | None
) -> None:
    """Log and notify that unwritable stored items were dropped on write."""
    logger.warning(
        "계좌 규칙 저장값에서 쓸 수 없는 항목을 버림: account=%s, dropped=[%s]",
        account_id,
        _describe_dropped(dropped),
    )
    if eventbus is None:
        return
    await eventbus.publish(
        NotificationEvent(
            level="warning",
            title="계좌 규칙 저장값에서 쓸 수 없는 항목을 버림",
            message=(
                f"계좌 {account_id} 의 거래 규칙을 저장하면서 규칙으로 만들 수 없고 "
                f"rule update로도 고칠 수 없는 항목 {len(dropped)}건을 버렸습니다. "
                "경고 로그에서 위치를 확인하고, 원문은 "
                f"ante config history {key} 의 이전 값"
                "(seed에서 읽었으면 설정 파일)에서 확인하세요."
            ),
            category="system",
        )
    )


def _discarded_value(stored: Any) -> str | None:
    """Describe a stored value that is rewritten whole, or ``None`` if it is kept."""
    if stored.state == "unreadable":
        return "unreadable"
    if stored.state == "value" and not isinstance(stored.value, list):
        return type(stored.value).__name__
    return None


def _put_rule_config(
    raw_rules: list[dict[str, Any]],
    rule_type: str,
    enabled: bool | None,
    params: dict[str, Any],
    create_rule: Callable[..., Any],
) -> dict[str, Any]:
    """Merge params into or append the rule of ``rule_type``; ``None`` keeps enabled."""
    for index, cfg in enumerate(raw_rules):
        if cfg.get("type") == rule_type:
            kept = cfg.get("enabled", True) if enabled is None else enabled
            if _is_unbuildable(index, cfg, create_rule):
                raw_rules[index] = item_to_rule_config(rule_type, kept, params)
            else:
                raw_rules[index] = {
                    **cfg,
                    **params,
                    "type": rule_type,
                    "enabled": kept,
                }
            return raw_rules[index]
    new_enabled = True if enabled is None else enabled
    new_config = item_to_rule_config(rule_type, new_enabled, params)
    raw_rules.append(new_config)
    return new_config


async def update_account_rule_config(
    *,
    account_service: Any,
    dynamic_config: Any,
    account_id: str,
    rule_type: str,
    params: dict[str, Any],
    changed_by: str,
    enabled: bool | None = None,
    config: Any | None = None,
    audit_logger: Any | None = None,
    eventbus: Any | None = None,
) -> dict[str, Any]:
    """Validate and persist one account-scoped stored rule override.

    It stores the full ``accounts.{account_id}.rules`` list through
    ``DynamicConfigService`` so ``ConfigChangedEvent`` and dynamic config history
    remain the single mutation path. A read failing other than by a value
    ``read()`` reports as unreadable stores nothing and propagates; an unreadable
    or non-list value is rewritten whole with a warning.
    """
    from ante.rule.engine import RULE_REGISTRY, RuleEngine

    await account_service.get(account_id)

    if rule_type not in RULE_REGISTRY:
        raise ValueError(
            f"알 수 없는 룰 타입: {rule_type!r}. "
            f"가능한 값: {list(RULE_REGISTRY.keys())}"
        )

    _reject_rule_item_keys(params)
    rule_class = RULE_REGISTRY[rule_type]
    validation_errors = _priority_errors(params) + rule_class.config_errors(
        item_to_rule_config(rule_type, True, params)
    )
    if validation_errors:
        raise ValueError(f"룰 config 검증 실패: {'; '.join(validation_errors)}")

    async with _account_lock(dynamic_config, account_id):
        key = account_rules_config_key(account_id)
        stored = await dynamic_config.read(key)
        discarded = _discarded_value(stored)
        raw_rules: list[dict[str, Any]] = []
        if discarded is None and stored.state == "value":
            raw_rules = stored.value

        if not raw_rules and config is not None and hasattr(config, "get"):
            value = config.get(key)
            if isinstance(value, list):
                raw_rules = list(value)

        raw_rules, dropped = _drop_unwritable_items(
            raw_rules, RuleEngine._create_rule, RULE_REGISTRY
        )
        new_config = _put_rule_config(
            raw_rules, rule_type, enabled, params, RuleEngine._create_rule
        )
        merged_errors = rule_class.config_errors(new_config)
        if merged_errors:
            raise ValueError(f"룰 config 검증 실패: {'; '.join(merged_errors)}")
        enabled = new_config["enabled"]

        await dynamic_config.set(key, raw_rules, category="rule", changed_by=changed_by)
    if discarded is not None:
        logger.warning(
            "계좌 규칙 저장값 전체를 쓰지 않고 다시 썼다: "
            "account=%s, key=%s, stored=%s",
            account_id,
            key,
            discarded,
        )
    if dropped:
        await _report_dropped(account_id, key, dropped, eventbus)

    if audit_logger is not None:
        await audit_logger.log(
            member_id=changed_by,
            action="account.rule.update",
            resource=f"account:{account_id}:rule:{rule_type}",
            detail=f"rule update: {rule_type} enabled={enabled}",
            ip="",
        )

    return {
        "account_id": account_id,
        "rule_type": rule_type,
        "rule": rule_config_to_item(new_config),
        "dropped_items": _dropped_summary(dropped),
    }


def _rule_type_name(item: Any) -> str | None:
    """Return the item's ``type`` when it is a string, else ``None``."""
    field = item.get("type") if isinstance(item, dict) else None
    return field if isinstance(field, str) else None


def _drop_unbuildable_strategy_items(
    stored: dict[Any, Any], build_rules: Callable[[object], Any]
) -> tuple[dict[str, Any], list[str]]:
    """Keep buildable items of each stored strategy and describe dropped ones."""
    kept: dict[str, Any] = {}
    dropped: list[str] = []
    for strategy_id, items in stored.items():
        if not isinstance(items, list):
            dropped.append(
                f"strategy={strategy_id!r} value={type(items).__name__} index=-"
            )
            continue
        kept[strategy_id] = []
        for index, item in enumerate(items):
            try:
                build_rules([item])
            except Exception:
                described = (
                    f"strategy={strategy_id!r} index={index} "
                    f"item={type(item).__name__} rule_type={_rule_type_name(item)}"
                )
                logger.debug(
                    "전략 규칙 항목을 만들 수 없음: %s", described, exc_info=True
                )
                dropped.append(described)
                continue
            kept[strategy_id].append(item)
    return kept, dropped


async def _report_dropped_strategy_items(
    account_id: str, key: str, dropped: list[str], eventbus: Any | None
) -> None:
    """Log and notify dropped stored strategy rule items, never their values."""
    logger.warning(
        "전략 규칙 저장값에서 쓸 수 없는 항목을 버림: account=%s, dropped=[%s]",
        account_id,
        "; ".join(dropped),
    )
    if eventbus is None:
        return
    await eventbus.publish(
        NotificationEvent(
            level="warning",
            title="전략 규칙 저장값에서 쓸 수 없는 항목을 버림",
            message=(
                f"계좌 {account_id} 의 전략 규칙을 저장하면서 규칙으로 만들 수 없는 "
                f"항목 {len(dropped)}건을 버렸습니다. 경고 로그에서 위치를 확인하고, "
                f"원문은 ante config history {key} 의 이전 값에서 확인하세요."
            ),
            category="system",
        )
    )


async def store_strategy_rule_config(
    *,
    dynamic_config: Any,
    account_id: str,
    strategy_id: str,
    rules: list[Any],
    changed_by: str,
    build_strategy_rules: Callable[[object], Any],
    build_rules: Callable[[object], Any],
    snapshot: Callable[[], tuple[list[dict[str, Any]], str | None]],
    eventbus: Any | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Persist one strategy's rule list in the account's stored strategy rules.

    A read failing other than by an undecodable value stores nothing and
    propagates. An undecodable or non-dict value, a non-list strategy value and
    unbuildable items of other strategies are dropped and reported. Nothing is
    stored unless the whole dict builds. ``snapshot`` is called right after the
    write, still under the key lock, and its result is returned.
    """
    key = strategy_rules_config_key(account_id)
    locks = _STRATEGY_LOCKS.setdefault(dynamic_config, {})
    async with locks.setdefault(key, asyncio.Lock()):
        stored = await dynamic_config.read(key)
        current: dict[str, Any] = {}
        dropped: list[str] = []
        if stored.state == "unreadable":
            dropped = ["value=unreadable"]
        elif isinstance(stored.value, dict):
            current, dropped = _drop_unbuildable_strategy_items(
                stored.value, build_rules
            )
        elif stored.state == "value":
            dropped = [f"value={type(stored.value).__name__}"]
        current[strategy_id] = rules
        build_strategy_rules(current)
        await dynamic_config.set(
            key, current, category="strategy_rule", changed_by=changed_by
        )
        loaded = snapshot()
    if dropped:
        await _report_dropped_strategy_items(account_id, key, dropped, eventbus)
    return loaded
