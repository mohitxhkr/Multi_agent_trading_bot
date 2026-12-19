import time
from multiagent_team.data_validator import MarketDataValidator


def candle_feed(series):
    def get(symbol, resolution="15", **kwargs):
        step = MarketDataValidator.RESOLUTION_SECONDS[resolution]
        end = int(time.time()) // step * step
        times = [end - i * step for i in range(len(series["c"]), 0, -1)]
        return {"success": True, "result": dict(series, t=times)}
    return get
