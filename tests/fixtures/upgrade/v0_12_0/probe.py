from ante.strategy import Signal, Strategy, StrategyMeta


class Probe(Strategy):
    meta = StrategyMeta(
        name="probe", version="1.0.0", description="upgrade probe", exchange="*"
    )

    async def on_step(self, context: dict) -> list[Signal]:
        return []
