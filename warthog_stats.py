"""Keep the existing Warthog Discord Stats voice-channel names current."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import signal
import threading
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


STATUS_URL = "https://wartnode.com/api/v1/mainnet/status"
OVERVIEW_URL = "https://wartnode.com/api/v1/mainnet/overseer/overview"
PRICE_URL = "https://safe.trade/api/v2/trade/public/currencies/wart"
DISCORD_API = "https://discord.com/api/v10"
DEFAULT_GUILD_ID = "1126486458698584107"
LABELS = (
    "Height",
    "Hashrate",
    "Accounts",
    "Transactions",
    "Supply",
    "Price",
    "Marketcap",
)
LOG = logging.getLogger("warthog_stats")


@dataclass(frozen=True)
class Config:
    token: str
    guild_id: str
    category_name: str
    interval_seconds: int

    @classmethod
    def from_environment(cls) -> Config:
        token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
        guild_id = os.getenv("DISCORD_GUILD_ID", DEFAULT_GUILD_ID).strip()
        category_name = os.getenv("STATS_CATEGORY_NAME", "Stats").strip()
        if not token:
            raise ValueError("DISCORD_BOT_TOKEN is required")
        if not re.fullmatch(r"[0-9]{17,20}", guild_id):
            raise ValueError("DISCORD_GUILD_ID must be a Discord snowflake ID")
        if not category_name:
            raise ValueError("STATS_CATEGORY_NAME cannot be empty")
        try:
            interval_seconds = int(os.getenv("POLL_INTERVAL_SECONDS", "600"))
        except ValueError as exc:
            raise ValueError("POLL_INTERVAL_SECONDS must be an integer") from exc
        if interval_seconds < 60:
            raise ValueError("POLL_INTERVAL_SECONDS must be at least 60")
        return cls(token, guild_id, category_name, interval_seconds)


class HttpClient:
    """Small JSON client with bounded retries for transient errors and 429s."""

    def __init__(self, timeout_seconds: int = 15) -> None:
        self.timeout_seconds = timeout_seconds

    def request_json(
        self,
        url: str,
        *,
        method: str = "GET",
        token: str | None = None,
        body: dict[str, str] | None = None,
    ) -> Any:
        headers = {"Accept": "application/json", "User-Agent": "warthog-stats/1.0"}
        if token is not None:
            headers["Authorization"] = f"Bot {token}"
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")

        for attempt in range(3):
            request = Request(url, data=data, headers=headers, method=method)
            try:
                with urlopen(request, timeout=self.timeout_seconds) as response:
                    raw = response.read(2_000_001)
                    if len(raw) > 2_000_000:
                        raise ValueError("response exceeds 2 MB")
                    return json.loads(raw.decode("utf-8"), parse_float=Decimal)
            except HTTPError as exc:
                if exc.code == 429 and attempt < 2:
                    retry_after = self._retry_after(exc)
                    if retry_after <= 60:
                        LOG.warning("Rate limited on %s; retrying in %.1f seconds", urlsplit(url).path, retry_after)
                        time.sleep(retry_after)
                        continue
                if exc.code in (500, 502, 503, 504) and attempt < 2:
                    time.sleep(2**attempt)
                    continue
                raise RuntimeError(f"{method} {urlsplit(url).path}: HTTP {exc.code}") from exc
            except (URLError, TimeoutError, OSError) as exc:
                if attempt < 2:
                    time.sleep(2**attempt)
                    continue
                raise RuntimeError(f"{method} {urlsplit(url).path}: connection failed") from exc
            except (UnicodeError, json.JSONDecodeError, ValueError) as exc:
                raise RuntimeError(f"{method} {urlsplit(url).path}: invalid JSON response") from exc
        raise AssertionError("unreachable")

    @staticmethod
    def _retry_after(error: HTTPError) -> float:
        value = error.headers.get("Retry-After", "5")
        try:
            return max(0.0, float(value))
        except (TypeError, ValueError):
            return 5.0


def value_at(payload: Any, *path: str) -> Any:
    if not isinstance(payload, dict):
        raise ValueError("response must be an object")
    meta = payload.get("meta")
    if isinstance(meta, dict) and (meta.get("enabled") is False or meta.get("stale") is True):
        raise ValueError("source is disabled or stale")
    value = payload
    for key in path:
        if not isinstance(value, dict) or key not in value:
            raise ValueError(f"missing {'.'.join(path)}")
        value = value[key]
    return value


def nonnegative_decimal(value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ValueError("expected a decimal number")
    text = str(value).strip().replace(",", "")
    if text.upper().endswith(" WART"):
        text = text[:-5].strip()
    try:
        result = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError("invalid decimal number") from exc
    if not result.is_finite() or result < 0:
        raise ValueError("number must be finite and nonnegative")
    return result


def nonnegative_int(value: Any) -> int:
    result = nonnegative_decimal(value)
    if result != result.to_integral_value():
        raise ValueError("expected a whole number")
    return int(result)


def whole_display(value: Decimal) -> str:
    return f"{int(value.to_integral_value(rounding=ROUND_HALF_UP)):,}"


def two_decimal_display(value: Decimal) -> str:
    return f"{value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):,.2f}"


def channel_names(status: Any, overview: Any, trade: Any) -> tuple[dict[str, str], list[str]]:
    """Build names independently so one missing field does not freeze other stats."""
    names: dict[str, str] = {}
    errors: list[str] = []

    def add(label: str, make_name: Any) -> None:
        try:
            names[label] = make_name()
        except (ValueError, InvalidOperation) as exc:
            errors.append(f"{label}: {exc}")

    add("Height", lambda: f"Height: {nonnegative_int(value_at(status, 'data', 'head', 'height')):,}")
    add(
        "Hashrate",
        lambda: "Hashrate: "
        + two_decimal_display(nonnegative_decimal(value_at(status, 'data', 'head', 'hashrate')) / Decimal(10**12))
        + " TH/s",
    )
    add("Accounts", lambda: f"Accounts: {nonnegative_int(value_at(overview, 'data', 'watches', 'addresses')):,}")
    add("Transactions", lambda: f"Transactions: {nonnegative_int(value_at(overview, 'data', 'totals', 'eventCount')):,}")

    supply: Decimal | None = None
    price: Decimal | None = None
    try:
        supply = nonnegative_decimal(value_at(overview, "data", "totals", "netIssuance", "formatted"))
        names["Supply"] = f"Supply: {whole_display(supply)}"
    except (ValueError, InvalidOperation) as exc:
        errors.append(f"Supply: {exc}")
    try:
        price = nonnegative_decimal(value_at(trade, "price"))
        names["Price"] = f"Price: ${two_decimal_display(price)}"
    except (ValueError, InvalidOperation) as exc:
        errors.append(f"Price: {exc}")
    if supply is not None and price is not None:
        names["Marketcap"] = f"Marketcap: ${whole_display(supply * price)}"
    else:
        errors.append("Marketcap: supply or price unavailable")
    return names, errors


def find_channels(channels: Any, category_name: str, labels: Any) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Only select uniquely named voice channels in the requested category."""
    if not isinstance(channels, list):
        raise ValueError("Discord did not return a channel list")
    categories = [
        channel for channel in channels
        if isinstance(channel, dict) and channel.get("type") == 4 and channel.get("name") == category_name
    ]
    if len(categories) != 1:
        raise ValueError(f"expected one {category_name!r} category, found {len(categories)}")
    category_id = categories[0].get("id")
    selected: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for label in labels:
        matches = [
            channel for channel in channels
            if isinstance(channel, dict)
            and channel.get("type") == 2
            and channel.get("parent_id") == category_id
            and isinstance(channel.get("name"), str)
            and channel["name"].startswith(f"{label}:")
        ]
        if len(matches) == 1:
            selected[label] = matches[0]
        else:
            errors.append(f"{label}: expected one voice channel, found {len(matches)}")
    return selected, errors


class DiscordClient:
    def __init__(self, http: HttpClient, config: Config) -> None:
        self.http = http
        self.config = config

    def channels(self) -> Any:
        return self.http.request_json(
            f"{DISCORD_API}/guilds/{self.config.guild_id}/channels", token=self.config.token
        )

    def rename(self, channel_id: str, name: str) -> None:
        self.http.request_json(
            f"{DISCORD_API}/channels/{channel_id}",
            method="PATCH",
            token=self.config.token,
            body={"name": name},
        )


def update_once(http: HttpClient, discord: DiscordClient, category_name: str, dry_run: bool = False) -> bool:
    payloads: dict[str, Any] = {}
    errors: list[str] = []
    for key, url in (("status", STATUS_URL), ("overview", OVERVIEW_URL), ("trade", PRICE_URL)):
        try:
            payloads[key] = http.request_json(url)
        except Exception as exc:
            errors.append(f"{key}: {exc}")

    names, value_errors = channel_names(
        payloads.get("status"), payloads.get("overview"), payloads.get("trade")
    )
    errors.extend(value_errors)
    if not names:
        for error in errors:
            LOG.warning(error)
        return False

    channels, channel_errors = find_channels(discord.channels(), category_name, names)
    errors.extend(channel_errors)
    updated = 0
    unchanged = 0
    for label in LABELS:
        channel = channels.get(label)
        if channel is None:
            continue
        desired = names[label]
        current = channel["name"]
        if current == desired:
            unchanged += 1
            continue
        if dry_run:
            LOG.info("Would rename %r to %r", current, desired)
            continue
        try:
            discord.rename(str(channel["id"]), desired)
            LOG.info("Renamed %r to %r", current, desired)
            updated += 1
        except Exception as exc:
            errors.append(f"{label}: Discord rename failed: {exc}")
    for error in errors:
        LOG.warning(error)
    LOG.info("Cycle complete: %d renamed, %d unchanged, %d issues", updated, unchanged, len(errors))
    return not errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="update once and exit")
    parser.add_argument("--dry-run", action="store_true", help="show planned renames without changing Discord")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        config = Config.from_environment()
    except ValueError as exc:
        LOG.error("Configuration error: %s", exc)
        return 2

    http = HttpClient()
    discord = DiscordClient(http, config)
    stopped = threading.Event()
    signal.signal(signal.SIGTERM, lambda _signum, _frame: stopped.set())
    signal.signal(signal.SIGINT, lambda _signum, _frame: stopped.set())
    while not stopped.is_set():
        try:
            success = update_once(http, discord, config.category_name, args.dry_run)
        except Exception as exc:
            LOG.error("Cycle failed: %s", exc)
            success = False
        if args.once or args.dry_run:
            return 0 if success else 1
        stopped.wait(config.interval_seconds)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
