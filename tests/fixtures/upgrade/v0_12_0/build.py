"""v0.12.0의 코드로 이 디렉터리의 픽스처를 만든다 (#3770).

    python tests/fixtures/upgrade/v0_12_0/build.py <아직 없는 디렉터리>

결과는 ``<디렉터리>/out``에 놓인다(커밋된 파일을 스스로 덮어쓰지 않는다). 서버는
띄우지 않고 네트워크는 막는다. 시각, 무작위 ID, 해시, 암호문은 돌릴 때마다 다르다.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
COMMIT = "9d8fa8ce02c82b9e3c3bca22cf622f27ae7902d0"  # v0.12.0
CHILD_SECONDS = 120
KST = timezone(timedelta(hours=9))
MIDNIGHT_MARGIN = timedelta(minutes=10)
NOTE = (
    "토큰, 암호화 키, 비밀번호와 복구 키의 해시, 증권사 인증 정보의 암호문은 모두 "
    "build.py가 임시 디렉터리에서 새로 만든 이 테스트만의 가짜다."
)

LIVE = ("up-live", "up-held", "up-open", "up-freq")
# 켜 두면 장 시간 밖의 주문이 모두 거부되어 다른 규칙의 답을 가린다.
NO_HOURS = {"type": "trading_hours", "enabled": False}


def position_size(percent: float) -> dict[str, Any]:
    return {"type": "position_size", "enabled": True, "max_position_percent": percent}


RULES: dict[str, Any] = {
    "up-live": [
        NO_HOURS,
        {"type": "daily_loss_limit", "enabled": True, "max_daily_loss_percent": 0.05},
    ],
    "up-held": [NO_HOURS, position_size(0.1)],
    "up-open": [NO_HOURS],
    "up-freq": [
        NO_HOURS,
        {"type": "trade_frequency", "enabled": True, "max_trades_per_hour": 1},
    ],
    "up-zero": [position_size(0)],
    "up-second": [position_size(0.5), position_size(0)],
    "up-cap": [position_size(0.1)],
    "up-badkey": [{"type": "daily_loss_limit", "enabled": True, "max_loss_pct": 3.0}],
    "up-unknown": [{"type": "no_such_rule", "enabled": True}],
    "up-notlist": '[{"type": "position_size", "max_position_percent": 0.05}]',
}


def block_network() -> None:
    connect = socket.socket.connect

    def guarded(self: socket.socket, address: Any) -> None:
        if self.family != socket.AF_UNIX:
            raise OSError(f"build.py: 접속을 막았다: {address}")
        connect(self, address)

    def no_lookup(host: Any, *args: Any, **kwargs: Any) -> Any:
        raise socket.gaierror(f"build.py: 이름 풀이를 막았다: {host}")

    socket.socket.connect = guarded  # type: ignore[method-assign]
    socket.getaddrinfo = no_lookup


def refuse_near_midnight() -> None:
    now = datetime.now(KST)
    if (now - MIDNIGHT_MARGIN).date() != (now + MIDNIGHT_MARGIN).date():
        raise SystemExit("KST 자정 앞뒤 10분에는 「오늘」이 갈릴 수 있어 만들지 않는다")


def init_config(config_dir: Path) -> str:
    from ante.cli.main import cli

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        cli.main(
            ["--format", "json", "init", "--dir", str(config_dir)],
            prog_name="ante",
            standalone_mode=False,
        )
    return str(json.loads(out.getvalue())["token"])


async def create_accounts(s: Any) -> None:
    from ante.account import AccountService
    from ante.account.models import Account, TradingMode

    service = AccountService(db=s.db, eventbus=s.eventbus)
    await service.initialize()
    for account_id in RULES:
        live = account_id in LIVE
        credentials = {"app_key": "k", "app_secret": "s"}
        if live:
            credentials["account_no"] = f"12345678{LIVE.index(account_id) + 1:02d}"
        await service.create(
            Account(
                account_id=account_id,
                name=account_id,
                exchange="KRX" if live else "TEST",
                currency="KRW",
                broker_type="kis-domestic" if live else "test",
                trading_mode=TradingMode.LIVE if live else TradingMode.VIRTUAL,
                credentials=credentials,
                broker_config={"is_paper": True} if live else {},
            )
        )


async def seed_bots(s: Any, probe: Path) -> str:
    from ante.bot import BotConfig
    from ante.strategy.loader import StrategyLoader

    strategy = StrategyLoader.load(probe)
    record = await s.strategy_registry.register(probe, strategy.meta)

    async def create(bot_id: str, account_id: str, allocation: int) -> None:
        treasury = s.treasury_manager.get(account_id)
        if not treasury.account_balance:
            await treasury.set_account_balance(10_000_000)
        config = BotConfig(
            bot_id=bot_id,
            strategy_id=record.strategy_id,
            account_id=account_id,
            name=f"N-{bot_id}",
        )
        await s.bot_manager.create_bot(config, strategy, source_path=probe)
        await treasury.allocate(bot_id, allocation)

    await create("b-live", "up-live", 4_000_000)
    for account_id in RULES:
        if account_id != "up-live":
            await create(f"b-{account_id[3:]}", account_id, 1_000_000)
    await create("b-stopped", "up-open", 1_000_000)
    await create("b-reused", "up-cap", 500_000)
    await s.bot_manager.delete_bot("b-reused")
    await create("b-reused", "up-cap", 700_000)
    await create("b-gone", "up-cap", 300_000)
    await s.bot_manager.delete_bot("b-gone")
    return str(record.strategy_id)


async def seed_orders(s: Any, strategy_id: str) -> None:
    from ante.broker.fill_scheduler import business_date_kst
    from ante.eventbus import events

    today = business_date_kst(datetime.now(UTC))

    async def order(
        order_id: str,
        bot_id: str,
        side: str,
        symbol: str,
        quantity: int,
        price: int,
        filled: int,
    ) -> None:
        account_id = "up-open" if bot_id == "b-stopped" else f"up-{bot_id[2:]}"
        fields = dict(
            account_id=account_id,
            order_id=order_id,
            bot_id=bot_id,
            strategy_id=strategy_id,
            symbol=symbol,
            side=side,
            quantity=quantity,
            price=price,
            order_type="limit",
        )
        broker_order_id = f"B-{order_id}"
        await s.eventbus.publish(events.OrderValidatedEvent(**fields))
        await s.eventbus.publish(
            events.OrderSubmittedEvent(broker_order_id=broker_order_id, **fields)
        )
        await s.fill_applier.apply_cumulative(
            account_id=account_id,
            broker_order_id=broker_order_id,
            observed_cumulative=filled,
            avg_price=price,
            submitted_date=today,
        )
        await s.fill_outbox_publisher.catch_up_once()

    await order("o-live-1", "b-live", "buy", "005930", 10, 50_000, 10)
    await order("o-live-2", "b-live", "buy", "000660", 10, 100_000, 10)
    await order("o-live-3", "b-live", "sell", "000660", 10, 40_000, 10)
    await order("o-held", "b-held", "buy", "005930", 8, 10_000, 8)
    await order("o-freq", "b-freq", "buy", "005930", 1, 10_000, 1)
    await order("o-open", "b-open", "buy", "005930", 10, 10_000, 4)
    await order("o-stopped", "b-stopped", "buy", "005930", 10, 10_000, 4)
    await s.eventbus.publish(
        events.BotStoppedEvent(bot_id="b-stopped", account_id="up-open")
    )
    yesterday = datetime.now(KST).date() - timedelta(days=1)
    await s.treasury_manager.get("up-live").save_daily_snapshot(yesterday.isoformat())


async def seed(root: Path) -> str:
    """``main``의 조립 함수로 서비스를 세워 상태를 심고 만든 시각을 돌려준다."""
    from ante import main
    from ante.account.readiness import ReadinessFlag
    from ante.config import Config
    from ante.db.migrations import run_migrations

    s = main.Services()
    s.config = Config.load()
    await main._init_core(s)
    try:
        data_path = root / "config" / "data"
        await run_migrations(s.db, data_path=data_path)
        await create_accounts(s)
        await main._init_services(s)
        await main._init_account(s)
        await main._init_trading(s)
        main._init_context_factory(s)
        strategy_id = await seed_bots(s, root / "probe.py")
        for account_id in LIVE:
            for flag in ReadinessFlag:
                main._mark_runtime_ready(s, account_id, flag)
        await seed_orders(s, strategy_id)
        for account_id, rules in RULES.items():
            await s.dynamic_config.set(
                f"accounts.{account_id}.rules", rules, "rule", changed_by="fixture"
            )
        return datetime.now(UTC).isoformat()
    finally:
        if s.audit_cleanup_task is not None:
            s.audit_cleanup_task.cancel()
        await s.db.close()


def child(work: Path) -> None:
    """v0.12.0의 코드를 가리키는 프로세스에서 돈다."""
    import ante

    if work / "src" not in Path(ante.__file__).resolve().parents:
        raise SystemExit(f"v0.12.0의 사본이 아닌 ante를 불러왔다: {ante.__file__}")
    block_network()
    refuse_near_midnight()
    root, out = work / "root", work / "out"
    config = root / "config"
    token = init_config(config)
    built_at = asyncio.run(asyncio.wait_for(seed(root), CHILD_SECONDS / 2))
    with contextlib.closing(sqlite3.connect(config / "db" / "ante.db")) as conn:
        dump = "\n".join(conn.iterdump()).replace(str(root), "@ROOT@") + "\n"
        for (table,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        ).fetchall():
            (count,) = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()
            print(f"{table}: {count}")
    (out / "ante.sql").write_text(dump, encoding="utf-8")
    shutil.copy(config / "system.toml", out / "system.toml")
    key = next(
        line.split("=", 1)[1].strip().strip('"')
        for line in (config / "secrets.env").read_text(encoding="utf-8").splitlines()
        if line.startswith("ANTE_DB_ENCRYPTION_KEY=")
    )
    manifest = {
        "note": NOTE,
        "commit": COMMIT,
        "built_at": built_at,
        "token": token,
        "encryption_key": key,
        "sha256": {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (Path(__file__), out / "ante.sql")
        },
    }
    text = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    (out / "manifest.json").write_text(text, encoding="utf-8")


def parent(work: Path) -> None:
    """태그의 코드를 ``work``에 풀고 그 코드로 이 파일을 다시 부른다."""
    work.mkdir(parents=True)
    for name in ("home", "cwd", "out", "root"):
        (work / name).mkdir()
    shutil.copy(HERE / "probe.py", work / "root" / "probe.py")
    archive = subprocess.run(
        ["git", "archive", COMMIT, "src"],
        cwd=HERE.parents[3],
        capture_output=True,
        check=True,
    )
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(work, filter="data")
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(work / "home"),
        "ANTE_CONFIG_DIR": str(work / "root" / "config"),
        "ANTE_TOKEN_FILE": str(work / "no-token"),
        "PYTHONPATH": str(work / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    subprocess.run(
        [sys.executable, str(HERE / "build.py"), "--child", str(work)],
        cwd=work / "cwd",
        env=env,
        stdin=subprocess.DEVNULL,
        timeout=CHILD_SECONDS,
        check=True,
    )


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        child(Path(sys.argv[2]))
    else:
        parent(Path(sys.argv[1]).resolve())
