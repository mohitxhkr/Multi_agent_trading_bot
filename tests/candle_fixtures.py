import time
from multiagent_team.data_validator import MarketDataValidator


def candle_feed(series):
    def get(symbol, resolution="15", **kwargs):
        step = MarketDataValidator.RESOLUTION_SECONDS[resolution]
        end = int(time.time()) // step * step
        times = [end - i * step for i in range(len(series["c"]), 0, -1)]
        return {"success": True, "result": dict(series, t=times)}
    return get


def trend_snapshot(direction="NEUTRAL", now=None):
    now = int(time.time() if now is None else now)
    return {"15m": direction, "1h": direction, "4h": direction,
            "closes": {period: now - now % period for period in (900, 3600, 14400)}}


def attach_trend(orch, trade):
    from unittest.mock import Mock
    trade["trend_snapshot"] = trend_snapshot()
    orch.regime_analyst = Mock()
    orch.regime_analyst.analyze_symbol.return_value = {
        "symbol": trade["symbol"], "status": "CONFIRMED", "trend_snapshot": trend_snapshot()}
