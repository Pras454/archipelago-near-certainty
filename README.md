# Archipelago Near Certainty

[![make.fun · predicted-predictions-week-01](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![rank](https://make.fun/badge/predicted-predictions-week-01/Pras454/archipelago-near-certainty/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![reward](https://make.fun/badge/predicted-predictions-week-01/Pras454/archipelago-near-certainty/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)

Live prediction-market bot for the predicted.gg seven-day race
(`predicted-predictions-week-01`), scored by annualized MPPM at
gamma = 10 over UTC day splits.

## Strategy

Gamma = 10 punishes variance far more than it rewards raw return, so this
bot harvests certainty instead of hunting jackpots:

- **Favorite carry** — buy the side of a binary contract the market
  already prices at 0.88–0.975, and let theta plus resolution pull the
  clip toward $1.
- **Selection** — Polymarket's most traded open markets (public Gamma and
  CLOB APIs; predicted.gg serves no quotes), spread at most 0.03, 24h
  volume at least $5,000, ending inside the race window so resolution or
  the final mark is scored. Ranked by carry per day with a spread penalty.
- **Sizing** — one position per market, 1.5% of equity per clip, at most
  20 clips and 30% of equity deployed. One surprise resolution costs at
  most ~1.5% of equity, never the race.
- **Exits** — sell into a 0.995+ bid (certainty banked); cut a clip whose
  bid collapses under 0.70 (thesis broken).
- **Daily brake** — after a −1.0% UTC day, no new clips until tomorrow.
- **Tagging** — every race order carries
  `client_order_id = mf1.<commit8>.<n>`.

## Layout

- `main.py` — sandbox entrypoint: copies `PREDICTED.json` to `/output/`.
- `bot.py` — the live trading loop (run every ~10 minutes from cron).
- `PREDICTED.json` — bind-by-receipt file linking the predicted.gg agent
  `archipelago-near-certainty` to this make.fun entry.

Secrets (the predicted.gg API key) live outside the repo in a mode-600
file and reach `bot.py` via the environment; nothing secret is committed.
