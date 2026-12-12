# Time Machine replay

The live screening path uses 90 days of closed 15-minute bars by default. If the sample is too small, it can retry once at 180 days. A negative mean in the primary window prevents approval on extension. The same asset, direction and strategy family are used throughout. At the signal close, the last 14 price changes define a regime. Absolute net movement below 20% of total movement, or a flat series, counts as a range. Otherwise the sign determines up or down. Each historical signal uses only its own preceding data for this comparison.

This is a candle-pattern estimate. Historical news, order depth, tick-by-tick fills and the full live scoring pipeline are unavailable. The current strategy's volatility setting determines trailing behavior. One-minute bars are requested for the latest two days. The engine uses a minute path only when all 15 bars reproduce the parent OHLC exactly. Otherwise it uses the 15-minute bar and assumes the stop first on ambiguous touches unless the opening price resolves the order. Coverage counts refer to parent bars.

## Mixed live data and demo execution

The scanner uses the market data venue for candles, signal ticks, funding intervals and replay fees. If the market product cannot be verified, the replay rejects the candidate. For daily and weekly candles the range check uses twice and three times the intraday threshold respectively. The default limits are 15% intraday, 30% daily and 45% weekly. More than five breaches reject a series. OHLC consistency, spacing and freshness checks still apply.

Only the combination of Delta India live data and the India testnet execution endpoint translates a signal to demo prices. The scanner checks a fresh quote from each venue, rejects gaps over 5%, then anchors the demo order to the testnet ask for a buy or bid for a sell. It scales stop, target and ATR distances proportionally, applies the demo tick and checks reward/risk again before sizing. The cost allowance uses the larger of the replay and demo reserves.

The live signal stays on the chart and subscriber card. The approval card identifies the testnet order. Each venue's price is checked against its own original reference before and after human approval. The 1% drift limit remains in force on each venue. The bot never moves the approved levels to chase a changed price.

## Costs and risk

Both legs use the product taker commission on their respective notionals, with the [India fee tax](https://www.delta.exchange/fees) modeled at 18% of commission. Each leg also pays half the full spread and one-way slippage. The candidate's spread is a proxy for the historical spread. Without it, the following estimates apply. Slippage is assumed throughout. These assumptions have not been calibrated to account fills.

| Symbol | Full spread in bps | Slippage per fill in bps | Paper days, recent / primary / extended |
| --- | ---: | ---: | --- |
| BTCUSD | 1 | 2 | 30 / 90 / 180 |
| ETHUSD | 2 | 2 | 30 / 90 / 180 |
| SOLUSD | 4 | 3 | 30 / 60 / 120 |
| PAXGUSD | 3 | 3 | 60 / 120 / 180 |

Override assumptions with `TM_<SYMBOL>_SPREAD_BPS` and `TM_<SYMBOL>_SLIPPAGE_BPS`. One basis point equals 0.01%. Product metadata supplies the commission fraction and [settlement interval](https://www.delta.exchange/support/solutions?articleId=80001183756). The current schedule and fees are applied across the window, so historical schedule or fee changes can affect estimates.

The [Delta candle API](https://docs.delta.exchange/#get-historical-ohlc-candles) supplies hourly `FUNDING:<symbol>` rates in percentage points. A value of 0.01 becomes 0.0001. Only UTC settlement boundaries strictly after entry through the opening of the exit bar count. Replay assumes settlement precedes new entries and intrabar fills at the boundary. Positive funding costs longs and credits shorts. The underlying candle open approximates the settlement price. Missing required rates prevent approval.

One R equals the initial stop distance plus the modeled cost of entering and stopping out, with a minimum cost allowance of 0.16% of entry notional. Net R divides signed price P&L less execution costs and signed funding by this initial risk. Gross R uses the same denominator. EV averages all closed outcomes, including timeouts and breakevens. Profit factor divides positive net R by the magnitude of negative net R. Position sizing uses the same risk reserve. Trailing triggers remain multiples of the original price distance.

## Evidence required

Default thresholds include at least 30 decisive trades, net EV of +0.10R or more, profit factor of at least 1.15 and a positive lower endpoint on the 95% circular block bootstrap interval. The block length is the rounded cube root of total outcomes. This is an estimate of sampling uncertainty. Repeated searches over strategies can still overfit.

The latest 30 days must have at least five decisive outcomes and nonnegative mean net R. Three chronological partitions reserve the last 35% of each for evaluation after an embargo of one simulation horizon. Both the latest holdout and pooled holdouts must meet minimum counts, win rate and nonnegative net EV. Existing overall win-rate and loss-streak checks also apply. Wilson lower bounds are diagnostic. Treat metrics from insufficient samples as descriptive only.

## Offline comparison

Run `python scripts/compare_time_machine.py path/to/decisions.json path/to/new_results.csv`. The output path must be new. The script reads a JSON array of candidate dictionaries with symbol, side, strategy ID, entry, stop, target and `ts` in UTC seconds at a closed quarter-hour. Place these files beside the decisions, replacing SYMBOL with each instrument.

* `hist_SYMBOL_15.json` and `hist_SYMBOL_60.json` contain parallel ascending t, o, h, l, c, v arrays with timestamps in seconds. Include the entire longest window before each decision.
* `product_SYMBOL.json` contains the product record. `funding_SYMBOL.json` maps UTC seconds to hourly percentage points.
* Optional `minute_SYMBOL.json` contains Delta minute candle records with time, open, high, low, close and volume.

Each report includes the proposed windows and a fixed 90-day reference. The paper comparison uses the proposed recent period throughout, including 60 days for PAXG. All three proposed windows must pass independently for `all_windows_pass`. Paper reports always set `passed` to false. Candidate windows overlap. Their counts do not represent independent trades. Validate on separate dates and both sides before changing production windows.
