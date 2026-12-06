# Warthog Discord stats

This small bot updates the **existing locked voice-channel names** in the Warthog Network Discord server's **Stats** category. It creates no channels and does not change their permissions or order. It leaves **Fund (WART)** and **Stable Reserve** untouched.

| Channel | Source |
| --- | --- |
| Height, Hashrate | [WartNode mainnet status](https://wartnode.com/api/v1/mainnet/status) |
| Accounts, Transactions, Supply | [WartNode Overseer overview](https://wartnode.com/api/v1/mainnet/overseer/overview) |
| Price | [Safe.Trade WART](https://safe.trade/api/v2/trade/public/currencies/wart) |
| Marketcap | Full precision supply × price |

Hashrate is shown in TH/s. Transactions include mining rewards. Price comes from WART/USDT, so its `$` label is an approximate USD value. The bot uses the full price for market cap before rounding the displayed values.

## Setup

1. Create a Discord bot application and invite it to the Warthog Network server with **View Channels** and **Manage Channels** permissions. Give its role access to the Stats category if that category has private overrides. No Gateway intents, Administrator permission, or webhook are needed.
2. Copy `.env.example` to `.env` and put the bot token in `DISCORD_BOT_TOKEN`. The guild ID is already set to the Warthog Network server observed in Discord. Keep `.env` private.
3. Run a preview: `docker compose run --rm stats python warthog_stats.py --dry-run`.
4. Start the updater: `docker compose up -d --build`.

The bot discovers the seven voice channels by their `Height:`, `Hashrate:`, etc. prefixes inside the `Stats` category. If a channel is missing or duplicated, it skips that metric and logs the issue. It changes a name only when the displayed value changes. The default poll interval is 10 minutes. A failed or stale API response leaves the affected names as they are; other valid metrics can still update. Discord rate limits are retried with a bounded wait.

To run without Docker, use Python 3.12 or newer, set the variables from `.env.example` in the environment, and run `python warthog_stats.py`. Use `--once` for a single update. The Python standard library is the only dependency.

Before enabling this bot, stop the previous updater if it is still running so both bots do not rename the same channels.

## Tests

Run `python -m unittest discover -s tests -v`.
