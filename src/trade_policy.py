"""Price and cost conventions shared by selection, replay and position management."""

ROUND_TRIP_COST = 0.0016
MIN_NET_EV = 0.10
MIN_PROFIT_FACTOR = 1.15


def trailing_levels(current_r, stage, entry, risk, volatile=False):
    """Return the next stop and optional extended target in initial risk units."""
    if current_r >= 4.7:
        return 5, max(3.75 if volatile else 4.0, current_r - (0.75 if volatile else 0.55)), current_r + 1
    if stage < 4 and current_r >= 3.7:
        return 4, 2.75 if volatile else 3.0, 5.0
    if stage < 3 and current_r >= 2.7:
        return 3, 1.75 if volatile else 2.0, 4.0
    if stage < 2 and current_r >= 1.7:
        return 2, 0.8 if volatile else 1.0, 3.0
    if stage < 1 and current_r >= (0.95 if volatile else 0.85):
        return 1, -0.25 if volatile else min(0.35, max(0.15, entry * ROUND_TRIP_COST / risk)), None
    return stage, None, None
