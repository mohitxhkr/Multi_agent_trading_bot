# BTC and ETH paper worker

## Render demo experiment

The existing web service runs SC29 continuously without a calendar cutoff. It requires the India testnet environment, the exact India demo API endpoint and a private owner chat. Set `PAPER_SCALP_ALERTS=false` to disable new proposals. The exchange monitor stays available for outstanding demo orders. Run only one server instance. No additional worker is required.

The service uses long and short signals and a delayed limit from worker.py with a 1:2 initial gross target. The standalone simulator below retains its original targets. The new five-minute experiment has its own approval route and does not use the ordinary fifteen-minute Time Machine model. The regular 15m pipeline has separate strategy rules. Risk Gatekeeper evaluates actual and reserved exposure, then the demo safety controller checks the one-contract order using its 2R minimum. Both India demo paths use a 2R minimum. See [the rollback audit](../docs/rollback-audit.md).

Only the private owner can confirm a specific card before minute four after signal close. Rejection, timeout or restart invalidates it. After approval the bot sets and verifies 25x demo leverage, rechecks risk and liquidity and submits one post-only bracket. It requests cancellation at minute five and a reduce-only exit at the end of the 29th fill minute or if it cannot verify protection for an identified fill. Exchange state and the sc29 client order ID support recovery. Network outages, Render sleep, exchange delays and restarts can delay these actions. Check Delta if the bot reports uncertainty. Counts reset on restart. For the review export demo orders, fills and transactions including fees and funding. A proposal is not a fill.

### Optional add

One new same-direction signal can prompt a separate Confirm add card on a profitable, protected SC29 demo position. Only this add has a separate cooldown. A new entry retains the usual cooldown. The bot verifies the original fill, both bracket legs and the combined risk. It tightens the stop before submitting one same-direction IOC limit with an ad29 ID. The add may pay a taker fee. The new stop remains even if the add fails. The add aims at 2R before costs at its limit price, with the original target and exit deadline. Combined risk and reward depend on actual fills. It checks coverage of both contracts and requests a reduce-only exit if protection is incomplete. The check, amendment and order are separate exchange calls and cannot be atomic.

### Agent checks

SC29-v4 runs the portfolio monitor, BTC/ETH regime scan, news and exposure checks, the Strategy Agent's five-minute detector and adaptive blacklist, Time Machine, Risk Gatekeeper and the demo safety controller before proposing and again after approval. The monitor can close an unsafe trade without waiting for a new signal. A missing sentiment report is logged. Explicit news, liquidity, exchange, cash, direction and risk vetoes remain binding.

The demo Time Machine uses 6,000 closed minutes ending at the signal, equivalent to 400 fifteen-minute candles. The latest history is cached by asset, close and range/trend regime. It reconstructs the delayed passive signal and requires a trade-through after a minute for approval. Stops take priority and targets cannot fill in the entry minute. It includes estimated friction, a time exit and a 30-minute cooldown. This is a base-entry simulation. It cannot reconstruct queue position, owner response, historical news, demo prices or additional fills.

The card reports standard-fee results. For demo screening, five recent consecutive losses even with a waived closing fee block a setup. Otherwise, with at least 12 same-regime fills, the mean R plus twice the sample standard error must be below zero even with the waiver for a historical veto. This heuristic does not establish profitability. Smaller samples carry a warning. Unusable market data and analysis failures stop proposals. The normal bot retains its existing 15-minute model and thresholds.

## Standalone simulator

This standalone Python 3.12 program reads public Delta India market data and simulates the combined delayed short strategy. It needs no API keys, account credentials, Telegram token or third-party runtime packages. No trading, bot or deployment code from the parent project is imported.

## Run

From this directory run `python -B -u worker.py`. For tests, run `python -m pytest -q paper_scalp` from the repository root with pytest installed.

For a future isolated Render deployment, create a **separate background worker** using branch `codex/paper-scalp-render`, root directory `paper_scalp`, build command `python --version`, start command `python -B -u worker.py`, auto-deploy off and one instance. Do not use the root render.yaml, the live web service or any shared environment groups. Set PAPER_DATA_DIR to the mount path of a dedicated persistent disk. Background workers and disks incur charges. This branch does not provision resources.

## Results

The first launch starts a new 30-day experiment on the next five-minute boundary. It does not transfer the current PC run. The directory defaults to paper-data. Use one process per directory. With persistent storage a restart restores the last checkpoint and records gaps for interrupted order tracking. Missed intervals cannot be recovered. After completion a hosted worker idles so Render does not keep restarting the test. Suspend it to stop compute billing and manage disk charges separately.

Read BTCUSD.json and ETHUSD.json for heartbeats, open paper trades, daily summaries by IST exit date and cumulative results. JSONL files contain events. Daily summaries including zero-trade days also appear in process logs. No Telegram messages are sent. Inspect missed scans and gaps before interpreting performance.

The detector uses 37 closed five-minute candles, waits one minute for confirmation, and simulates a one-contract passive short. A fresh quote must permit a resting sell limit and an aggressive buyer print of at least two contracts must cross the price by at least one tick and one basis point. The model uses completed one-minute bars for exits, honors stop priority and limits holding time to 29 minutes from the fill minute. Public trades cannot guarantee actual queue priority, slippage or fills.

Net R assumes enrollment in the [Delta Scalper Offer](https://www.delta.exchange/support/solutions?articleId=80001149608). Standard R charges the ordinary closing fee. Both estimates include opening costs. Stress R adds two basis points per leg. A clean run requires at least 30 closed trades per asset, a profit factor of at least 1.1 and five or more trades with positive stressed results per ten-day block. The worker never promotes itself to live trading.
