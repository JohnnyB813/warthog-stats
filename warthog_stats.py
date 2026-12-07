"""Keep the existing Warthog Discord Stats voice-channel names current."""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import signal
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


STATUS_URL = "https://wartnode.com/api/v1/mainnet/status"
OVERVIEW_URL = "https://wartnode.com/api/v1/mainnet/overseer/overview"
PRICE_URL = "https://safe.trade/api/v2/trade/public/currencies/wart"
DISCORD_API = "https://discord.com/api/v10"
DISCORD_USER_AGENT = "DiscordBot (https://github.com/JohnnyB813/warthog-stats, 1.0)"
DISCORD_GLOBAL_SCOPE = "Discord (global)"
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


class StopRequested(Exception):
    """The operator stopped the updater before its work finished."""


class RateLimited(RuntimeError):
    def __init__(self, scope: str, seconds: float) -> None:
        self.scope = scope
        super().__init__(f"{scope} rate limited for {seconds:.1f} seconds")


class HttpClient:
    """Small JSON client with bounded retries for transient errors and 429s."""

    def __init__(self, timeout_seconds: int = 15, *, stopped: threading.Event | None = None) -> None:
        self.timeout_seconds = timeout_seconds
        self.stopped = stopped if stopped is not None else threading.Event()
        self._retry_at: dict[str, float] = {}

    def _wait(self, seconds: float) -> None:
        if self.stopped.wait(seconds):
            raise StopRequested

    def request_json(
        self,
        url: str,
        *,
        method: str = "GET",
        token: str | None = None,
        body: dict[str, str] | None = None,
    ) -> Any:
        headers = {"Accept": "application/json", "User-Agent": "warthog-stats/1.0"}
        route = f"{method} {url}"
        scopes: tuple[str, ...] = (route,)
        if token is not None:
            headers["Authorization"] = f"Bot {token}"
            headers["User-Agent"] = DISCORD_USER_AGENT
            scopes = (DISCORD_GLOBAL_SCOPE, route)
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")

        for attempt in range(3):
            if self.stopped.is_set():
                raise StopRequested
            now = time.monotonic()
            for scope in scopes:
                if scope in self._retry_at:
                    remaining = self._retry_at[scope] - now
                    if remaining > 0:
                        raise RateLimited(scope, remaining)
                    self._retry_at.pop(scope, None)
            request = Request(url, data=data, headers=headers, method=method)
            try:
                with urlopen(request, timeout=self.timeout_seconds) as response:
                    raw = response.read(2_000_001)
                    if len(raw) > 2_000_000:
                        raise ValueError("response exceeds 2 MB")
                    return json.loads(raw.decode("utf-8"), parse_float=Decimal)
            except HTTPError as exc:
                if exc.code == 429:
                    with exc:
                        retry_after, global_limit = self._rate_limit(exc)
                    scope = DISCORD_GLOBAL_SCOPE if token is not None and global_limit else route
                    self._retry_at[scope] = time.monotonic() + retry_after
                    if retry_after > 60 or attempt == 2:
                        raise RateLimited(scope, retry_after) from exc
                    LOG.warning("Rate limited on %s, retrying in %.1f seconds", scope, retry_after)
                    self._wait(retry_after)
                    continue
                if exc.code in (500, 502, 503, 504) and attempt < 2:
                    self._wait(2**attempt)
                    continue
                raise RuntimeError(f"{method} {urlsplit(url).path}: HTTP {exc.code}") from exc
            except (URLError, TimeoutError, OSError) as exc:
                if attempt < 2:
                    self._wait(2**attempt)
                    continue
                raise RuntimeError(f"{method} {urlsplit(url).path}: connection failed") from exc
            except (UnicodeError, json.JSONDecodeError, ValueError) as exc:
                raise RuntimeError(f"{method} {urlsplit(url).path}: invalid JSON response") from exc
        raise AssertionError("unreachable")

    @staticmethod
    def _rate_limit(error: HTTPError) -> tuple[float, bool]:
        try:
            body = json.loads(error.read(16_384))
        except (ValueError, OSError, HTTPException):
            body = {}
        if not isinstance(body, dict):
            body = {}
        global_limit = (
            error.headers.get("X-RateLimit-Global", "").lower() == "true"
            or error.headers.get("X-RateLimit-Scope", "").lower() == "global"
            or body.get("global") is True
        )
        delays = []
        for value in (error.headers.get("Retry-After"), body.get("retry_after")):
            if not isinstance(value, (int, float, str)) or isinstance(value, bool):
                continue
            try:
                seconds = float(value)
            except (ValueError, OverflowError):
                if not isinstance(value, str):
                    continue
                try:
                    seconds = max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
                except (TypeError, ValueError, OverflowError, OSError):
                    continue
            if math.isfinite(seconds) and seconds >= 0:
                delays.append(seconds)
        return max(delays, default=5.0), global_limit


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
    text = str(value).strip()
    if text.upper().endswith(" WART"):
        text = text[:-5].strip()
    if "," in text:
        if not re.fullmatch(r"[+-]?[1-9][0-9]{0,2}(?:,[0-9]{3})+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", text):
            raise ValueError("invalid thousands grouping")
        text = text.replace(",", "")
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


def decimal_display(value: Decimal, places: int) -> str:
    quantum = Decimal(1).scaleb(-places)
    return f"{value.quantize(quantum, rounding=ROUND_HALF_UP):,f}"


def channel_names(status: Any, overview: Any, trade: Any) -> tuple[dict[str, str], list[str]]:
    """Build names independently so one missing field does not freeze other stats."""
    names: dict[str, str] = {}
    errors: list[str] = []

    def head_value(key: str) -> Any:
        if value_at(status, "data", "head", "synced") is not True:
            raise ValueError("mainnet head is not synchronized")
        return value_at(status, "data", "head", key)

    def replay_value(*path: str) -> Any:
        if value_at(overview, "meta", "replay", "complete") is not True:
            raise ValueError("Overseer replay is incomplete")
        return value_at(overview, "data", *path)

    def add(label: str, make_name: Callable[[], str]) -> None:
        try:
            names[label] = make_name()
        except (ValueError, InvalidOperation) as exc:
            errors.append(f"{label}: {exc}")

    add("Height", lambda: f"Height: {nonnegative_int(head_value('height')):,}")
    add(
        "Hashrate",
        lambda: "Hashrate: "
        + decimal_display(nonnegative_decimal(head_value("hashrate")) / Decimal(10**12), 2)
        + " TH/s",
    )
    add("Accounts", lambda: f"Accounts: {nonnegative_int(replay_value('watches', 'addresses')):,}")
    add("Transactions", lambda: f"Transactions: {nonnegative_int(replay_value('totals', 'eventCount')):,}")

    try:
        supply: Decimal | None = nonnegative_decimal(replay_value("totals", "netIssuance", "formatted"))
        names["Supply"] = f"Supply: {whole_display(supply)}"
    except (ValueError, InvalidOperation) as exc:
        supply = None
        errors.append(f"Supply: {exc}")
    try:
        price: Decimal | None = nonnegative_decimal(value_at(trade, "price"))
        names["Price"] = f"Price: ${decimal_display(price, 3)}"
    except (ValueError, InvalidOperation) as exc:
        price = None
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
        except StopRequested:
            raise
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
        except StopRequested:
            raise
        except RateLimited as exc:
            errors.append(f"{label}: {exc}")
            if exc.scope == DISCORD_GLOBAL_SCOPE:
                break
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

    stopped = threading.Event()
    http = HttpClient(stopped=stopped)
    discord = DiscordClient(http, config)
    single_run = args.once or args.dry_run
    signal.signal(signal.SIGTERM, lambda _signum, _frame: stopped.set())
    signal.signal(signal.SIGINT, lambda _signum, _frame: stopped.set())
    while not stopped.is_set():
        try:
            success = update_once(http, discord, config.category_name, args.dry_run)
        except StopRequested:
            break
        except Exception as exc:
            LOG.error("Cycle failed: %s", exc)
            success = False
        if single_run:
            return 0 if success and not stopped.is_set() else 1
        stopped.wait(config.interval_seconds)
    return 1 if single_run else 0


if __name__ == "__main__":
    raise SystemExit(main())
