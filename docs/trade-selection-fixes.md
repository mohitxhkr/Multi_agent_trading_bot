# Trade selection after the fixes

## Result for 11?12 December 2026

The main automatic scan produced 45 candidate observations after the direction and asset filters. All failed historical validation. Every one had negative estimated net expectancy in both the full history and the held-out windows. Repeated observations may refer to the same market move.

The supplied Render excerpt covers roughly 24 minutes. It shows 100-point BTC and SOL sell candidates that failed historical validation. The confluence score measures agreement between signals. A score of 100 does not imply a 100% probability of winning.

| Stage | Observations |
|---|---:|
| 96 completed 15-minute bars across four symbols | 384 |
| Passed strategy checks | 70 |
| Passed direction and asset rules | 45 |
| Passed historical validation | 0 |

| Symbol | Reached historical validation | Best average net return in R | Best held-out average in R |
|---|---:|---:|---:|
| BTCUSD | 11 | -0.22 | -0.01 |
| ETHUSD | 13 | -0.33 | -0.24 |
| SOLUSD | 15 | -0.19 | -0.11 |
| PAXGUSD | 6 | -0.49 | -0.52 |

One R is the simulated distance between entry and initial stop. The two best values in a row can come from different candidates. These are historical estimates for each setup, not realized returns during the day.

## Scope of the replay

The window ran from 18:15 IST on December 11 to 18:15 IST on December 12. The local replay used saved public Delta India candles, 90 days of preceding history per candidate, the 2.2 minimum from render.yaml, and isolated state. The simulated bid and ask both used the completed candle close. The simulator charged 0.16% round-trip friction and estimated funding. The replay used candles alone for the historical pattern checks, including the actual timeframe for hourly sweeps. It could not reproduce historical order books, intrabar execution, news sentiment, the Render environment, live account state or learning memory. It excludes manual requests, key-level alerts, scale-ins and exchange tick rounding. These counts cannot establish exactly which proposals the live bot saw over 24 hours.

## Operational changes

- Live scans exclude forming candles. The bot checks the execution venue quote, balances, margin, open positions and current risk before proposing and again after approval. Price or portfolio changes that invalidate the proposed plan require another scan.
- Historical validation checks the entry bar and applies trailing changes only after the active orders have been tested. The latest holdout and the pooled holdouts must both pass. The default minimum is five decisive observations in the latest holdout. The net expectancy minimum is 0.10R. The profit factor check uses all net losses and displays the actual 1.15 minimum.
- The scheduled scan ranks qualified proposals by held-out expectancy and the held-out Wilson lower bound. This ranking has yet to be evaluated in forward paper trading.
- The health endpoint shows the last scan status and daily rejection counts by symbol and gate. Counts roll over at midnight IST and persist while the state directory survives. The service uses separate counters for completed cycles and exceptions. A cycle can have multiple symbol rejections.
- Settlement uses confirmed entry order IDs, chronological fills, fees and funding. An unresolved exit stays pending and blocks another proposal for that symbol. Legacy trades without IDs, partial entries that never complete, and results outside the most recent 100 fills may need manual reconciliation. Existing journal and learning records were left untouched. The historical mismatch between the local journal and the verified dataset requires independent exchange records to resolve.

## Verification

The offline suite passed 229 tests with default settings and again with MIN_REWARD_TO_RISK set to 2.2 and dummy Telegram configuration. The 15 checks in scripts/audit_trade_selection.py passed. A synthetic winning control reached the risk gate and passed within the reduced posture budget. Tests used disposable state and disabled outbound connections. No exchange orders, messages or Render updates were issued.

Before enabling the revision on a live account, validate venue quote timestamps, funding reconciliation, confirmations and the daily rejection breakdown in paper mode. The tests establish software behavior only.
