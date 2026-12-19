# India demo policy after the rollback

Compared the 45 commits from d4eea41 (exclusive) to c6ef12d with 39e634d.
The effective rules below take precedence over older research defaults.

## Restored behavior

| Area | Behavior | Earlier references |
| --- | --- | --- |
| Data | Closed candles at one scan cutoff, EMA warmup, valid quotes, outages distinguished from no signal | 4effe8a, e943842, 25ee6bb |
| Strategy | Fast sweeps, 15m footprint, box and macro context, ATR buffers, trend fallback on failed reversal | bbe60a6, fd04966, b8fd4a4, 9787347 |
| Regular fresh setup | 1h direction, compatible 4h including neutral, 15m MACD, neutral or aligned footprint. Minimum score 93 and relative volume 0.90. FVG and impulse need 95. Impulse needs 1.50 relative volume. | c749905, 693a5aa, c45e531 |
| Replay | Regime matching, point-in-time ATR, closed 5m confirmation where available, intrabar checks, net costs, timeouts, trailing exits and paper observations | 04de603, 030360e, d46a41c, ae8fbc6, 6e0abdc |
| Pricing and safety | Live signal converted to demo prices before sizing. Recheck quotes, positions, wallet, liquidation buffer and risk after approval. | a6d17c8, c6ef12d |
| Operations | Daily levels, quieter radar, macro alerts, Telegram transport and status, shorter retry after failed delivery, subsequent eligible trades checked | 0d94cbb, 1f8a449, 6213b2d, cc56f9d, 0398945 |
| Exits | Volatility-dependent trailing rules, fills and outcome deduplication. SC29 retains separate brackets and deadline. | 9137099, 04de603 |

## Newer rules retained

- Only BTCUSD and ETHUSD entries. India demo orders need owner confirmation, 25x support and at least 2R before costs. SC29 uses a separate five-minute short detector, one contract and at most one independently approved add.
- The fresh trend filter does not score scale-ins, radar or SC29 as ordinary 15m setups. Those paths have their own qualification rules.
- Preserve the two-position ceiling, configured caps, exposure posture and correlation checks. Do not restore the older removal of these limits.
- Regular demo recent history uses up to 400 closed 15m bars. SC29 uses 6,000 closed minutes. Veto on five latest losses or a negative upper estimate (mean plus twice the standard error with at least 12 completed trades). A small sample alone is a warning. Invalid data and safety failures can still stop proposals.
- No 90/180-day extension, fixed win-rate floor or Monte Carlo veto in the demo decision. Offline comparison tools retain their own research policies.
- Regular long-window reports approximate the strategy using the proposed live percentage bracket, regime and historical 15m bars. SC29 replays the base entry with standard fees. Reports exclude scale-in fills, approval delays beyond the model and actual queue priority. Missing funding settlements use an estimated debit. Daily windows end at UTC midnight.
- Monte Carlo draws completed net R observations with replacement. Each of 1,000 seeded paths has the sample length and risks 1% of current equity per trade. Drawdown is measured from the running peak. Ruin means equity reaches half its initial value. Fewer than 12 outcomes suppress the simulation. These hypothetical results do not predict live profitability.
