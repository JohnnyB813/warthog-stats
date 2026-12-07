# Warthog Discord stats

This small bot updates the **existing locked voice-channel names** in the Warthog Network Discord server's **Stats** category. It creates no channels and does not change their permissions or order. It leaves **Fund (WART)** and **Stable Reserve** untouched.

| Channel | Source |
| --- | --- |
| Height, Hashrate | [WartNode mainnet status](https://wartnode.com/api/v1/mainnet/status) |
| Accounts, Transactions, Supply | [WartNode Overseer overview](https://wartnode.com/api/v1/mainnet/overseer/overview) |
| Price | [Safe.Trade WART](https://safe.trade/api/v2/trade/public/currencies/wart) |
| Marketcap | Full precision supply × price |

Hashrate is shown in TH/s. Transactions include mining rewards. Price comes from WART/USDT and is shown to three decimal places. Its `$` label is an approximate USD value. The bot uses the full price for market cap before rounding the displayed values.

## Setup

1. Create a Discord bot application and invite it to the Warthog Network server. Grant its role **View Channel**, **Connect**, and **Manage Channels** on the Stats category. Check each voice channel with its own permission overrides. Discord requires effective **Connect** permission to manage a voice channel, even when the bot only renames it. [Discord permission rules](https://docs.discord.com/developers/topics/permissions#implicit-permissions)
2. Copy `.env.example` to `.env` and put the bot token in `DISCORD_BOT_TOKEN`. The guild ID is already set to the Warthog Network server observed in Discord. Keep `.env` private.
3. Preview the proposed names with `docker compose run --rm stats python warthog_stats.py --dry-run`. Discord checks the bot's permission to rename a channel when the updater sends an edit.
4. Start the updater: `docker compose up -d --build`.

The bot finds the seven voice channels by their name prefixes inside the Stats category and polls every 10 minutes by default. It renames a channel when its displayed value changes. It skips missing or duplicate matches and logs the issue.

Height and Hashrate require a synchronized mainnet head. Accounts, Transactions, Supply, and Marketcap require a complete Overseer replay. If a source is stale, unavailable, or returns an invalid value, the bot skips the affected metrics for that poll.

The bot honors Discord’s retry deadline for the affected channel or, for a global limit, all Discord requests. It retries short waits within the same poll and defers waits over 60 seconds to a later poll. Stopping the service interrupts retry waits and prevents further requests after any request already in progress finishes.

To run without Docker, use Python 3.12 or newer, set the variables from `.env.example` in the environment, and run `python warthog_stats.py`. Use `--once` for a single update. The Python standard library is the only dependency.

Before enabling this bot, stop the previous updater if it is still running so both bots do not rename the same channels.

## Tests

Run `python -m unittest discover -s tests -v`.
