"""Seeded IID bootstrap of chronological, realized net R observations."""
import numpy as np


def _distribution(values):
    quantiles = np.percentile(values, (5, 25, 50, 75, 95))
    return {f"p{p}": round(float(q), 6) for p, q in zip((5, 25, 50, 75, 95), quantiles)}


def simulate_sequences(outcomes, *, risk_fraction, drawdown_limit, ruin_loss,
                       seed, minimum, detailed=False):
    """Start at 1 equity unit. Ruin means touching 1-ruin_loss at any step."""
    insufficient = dict(status="INSUFFICIENT_DATA", simulations=0)
    try:
        a = np.asarray(outcomes, dtype=float)
        if (a.ndim != 1 or not np.isfinite(a).all() or len(a) < max(6, minimum)
                or not 0 < risk_fraction < 1 or not 0 < drawdown_limit < 1
                or not 0 < ruin_loss <= 1):
            return insufficient
        n = 5000 if detailed else 1000
        rng = np.random.default_rng(seed)
        equity = np.ones(n)
        peak = equity.copy()
        trough = equity.copy()
        dd = np.zeros(n)
        streak = np.zeros(n, dtype=int)
        longest = streak.copy()
        sums = np.zeros(n)
        with np.errstate(over="raise", invalid="raise"):
            for _ in range(len(a)):
                r = a[rng.integers(len(a), size=n)]
                sums += r
                equity *= np.maximum(0, 1 + risk_fraction*r)
                peak = np.maximum(peak, equity)
                trough = np.minimum(trough, equity)
                dd = np.maximum(dd, 1-equity/peak)
                streak = np.where(r < 0, streak+1, 0)
                longest = np.maximum(longest, streak)
            final = _distribution(equity)
            ci = np.percentile(sums/len(a), [2.5, 97.5]).tolist()
            return dict(status="SIMULATED", simulations=n, seed=seed, horizon=len(a),
                        initial_equity=1.0, risk_fraction=risk_fraction,
                        assumption="IID resampling of net R, fixed fraction of current equity per trade",
                        probability_profit=float(np.mean(equity > 1)),
                        probability_loss=float(np.mean(equity < 1)),
                        expected_final_equity=float(equity.mean()),
                        median_final_equity=final["p50"], final_equity=final,
                        max_drawdown=_distribution(dd), drawdown_limit=drawdown_limit,
                        probability_drawdown_exceeded=float(np.mean(dd > drawdown_limit)),
                        longest_losing_streak=_distribution(longest),
                        ruin_loss=ruin_loss, risk_of_ruin=float(np.mean(trough <= 1-ruin_loss)),
                        mean_net_r_ci95=ci)
    except (ValueError, OverflowError, TypeError, FloatingPointError):
        return dict(status="ANALYSIS_ERROR", simulations=0)
