# BTC and ETH paper worker

## Render demo experiment

The existing web service runs a separate SC29 experiment through 19 January 2027 at 04:00 IST. It requires the India testnet environment, the exact India demo API endpoint and a private owner chat. Set `PAPER_SCALP_ALERTS=false` to disable new proposals. The exchange monitor stays available for outstanding demo orders. Run only one server instance. No additional worker is required.

The service uses the short signal and delayed limit from worker.py with a fixed 1:2 gross target. The standalone simulator below retains its original targets. The new five-minute experiment has its own approval route and does not use the ordinary fifteen-minute Time Machine model. The regular strategy pipeline is unchanged. Risk Gatekeeper evaluates actual and reserved exposure, then the demo safety controller checks the one-contract order using its 2R minimum. The regular safety controller retains the deployment minimum.

Only the private owner can confirm a specific card before minute four after signal close. Rejection, timeout or restart invalidates it. After approval the bot sets 10x demo leverage, rechecks risk and liquidity and submits one post-only bracket. It requests cancellation at minute five and a reduce-only exit at the end of the 29th fill minute or if it cannot verify protection for an identified fill. Exchange state and the sc29 client order ID support recovery. Network outages, Render sleep, exchange delays and restarts can delay these actions. Check Delta if the bot reports uncertainty. Counts reset on restart. For the review export demo orders, fills and transactions including fees and funding. A proposal is not a fill.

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
