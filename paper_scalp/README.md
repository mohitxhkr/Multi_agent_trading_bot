# BTC and ETH paper worker

This standalone Python 3.12 program reads public Delta India market data and simulates the combined delayed short strategy. It needs no API keys, account credentials, Telegram token or third-party runtime packages. No trading, bot or deployment code from the parent project is imported.

## Run

From this directory run `python -B -u worker.py`. For tests, run `python -m pytest -q paper_scalp` from the repository root with pytest installed.

For a future isolated Render deployment, create a **separate background worker** using branch `codex/paper-scalp-render`, root directory `paper_scalp`, build command `python --version`, start command `python -B -u worker.py`, auto-deploy off and one instance. Do not use the root render.yaml, the live web service or any shared environment groups. Set PAPER_DATA_DIR to the mount path of a dedicated persistent disk. Background workers and disks incur charges. This branch does not provision resources.

## Results

The first launch starts a new 30-day experiment on the next five-minute boundary. It does not transfer the current PC run. The directory defaults to paper-data. Use one process per directory. With persistent storage a restart restores the last checkpoint and records gaps for interrupted order tracking. Missed intervals cannot be recovered. After completion a hosted worker idles so Render does not keep restarting the test. Suspend it to stop compute billing and manage disk charges separately.

Read BTCUSD.json and ETHUSD.json for heartbeats, open paper trades, daily summaries by IST exit date and cumulative results. JSONL files contain events. Daily summaries including zero-trade days also appear in process logs. No Telegram messages are sent. Inspect missed scans and gaps before interpreting performance.

The detector uses 37 closed five-minute candles, waits one minute for confirmation, and simulates a one-contract passive short. A fresh quote must permit a resting sell limit and an aggressive buyer print of at least two contracts must cross the price by at least one tick and one basis point. The model uses completed one-minute bars for exits, honors stop priority and limits holding time to 29 minutes from the fill minute. Public trades cannot guarantee actual queue priority, slippage or fills.

Net R assumes enrollment in the [Delta Scalper Offer](https://www.delta.exchange/support/solutions?articleId=80001149608). Standard R charges the ordinary closing fee. Both estimates include opening costs. Stress R adds two basis points per leg. A clean run requires at least 30 closed trades per asset, a profit factor of at least 1.1 and five or more trades with positive stressed results per ten-day block. The worker never promotes itself to live trading.
