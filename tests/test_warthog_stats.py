import io
import json
import os
import signal
import sys
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from warthog_stats import (
    Config, DEFAULT_GUILD_ID, DISCORD_API, DiscordClient, HttpClient, OVERVIEW_URL, PRICE_URL,
    RateLimited, STATUS_URL, StopRequested, channel_names, find_channels, main, update_once,
)


def payloads():
    status = {
        "data": {"head": {"height": "5386514", "hashrate": "210000000000", "synced": True}},
        "meta": {"enabled": True, "stale": False},
    }
    overview = {
        "data": {
            "watches": {"addresses": "356341"},
            "totals": {"eventCount": "10529892", "netIssuance": {"formatted": "1,000,000.5"}},
        },
        "meta": {"enabled": True, "stale": False, "replay": {"complete": True}},
    }
    trade = {"price": "0.0249"}
    return status, overview, trade


def discord_channels():
    names = (
        "Height: 1", "Hashrate: 1 TH/s", "Accounts: 1", "Transactions: 1",
        "Supply: 1", "Price: $1", "Marketcap: $1", "Fund (WART): 123", "Stable Reserve: $456",
    )
    channels = [{"id": "category", "type": 4, "name": "Stats"}]
    channels.extend(
        {"id": str(index), "type": 2, "parent_id": "category", "name": name}
        for index, name in enumerate(names)
    )
    channels.append({"id": "another", "type": 2, "parent_id": "elsewhere", "name": "Height: 99"})
    return channels


class FakeHttp:
    def __init__(self, responses):
        self.responses = responses

    def request_json(self, url, **_kwargs):
        response = self.responses[url]
        if isinstance(response, Exception):
            raise response
        return response


class FakeDiscord:
    def __init__(self, channels):
        self._channels = channels
        self.renames = []

    def channels(self):
        return self._channels

    def rename(self, channel_id, name):
        self.renames.append((channel_id, name))


class WarthogStatsTests(unittest.TestCase):
    def test_formats_all_seven_metrics_with_full_precision_marketcap(self):
        names, errors = channel_names(*payloads())
        self.assertEqual(errors, [])
        self.assertEqual(names, {
            "Height": "Height: 5,386,514",
            "Hashrate": "Hashrate: 0.21 TH/s",
            "Accounts": "Accounts: 356,341",
            "Transactions": "Transactions: 10,529,892",
            "Supply": "Supply: 1,000,001",
            "Price": "Price: $0.025",
            "Marketcap": "Marketcap: $24,900",
        })

    def test_price_rounds_half_up_and_keeps_three_decimal_places(self):
        status, overview, _ = payloads()
        for price, expected in (("0.0245", "Price: $0.025"), ("0.02", "Price: $0.020")):
            with self.subTest(price=price):
                names, errors = channel_names(status, overview, {"price": price})
                self.assertEqual(errors, [])
                self.assertEqual(names["Price"], expected)

    def test_selects_only_unique_voice_channels_in_stats_category(self):
        channels = discord_channels()
        channels.append({"id": "text", "type": 0, "parent_id": "category", "name": "Height: wrong"})
        selected, errors = find_channels(channels, "Stats", ["Height", "Price"])
        self.assertEqual(errors, [])
        self.assertEqual(selected["Height"]["id"], "0")
        self.assertEqual(selected["Price"]["id"], "5")
        channels.append({"id": "duplicate", "type": 2, "parent_id": "category", "name": "Height: 2"})
        selected, errors = find_channels(channels, "Stats", ["Height"])
        self.assertNotIn("Height", selected)
        self.assertEqual(len(errors), 1)

    def test_updates_seven_existing_channels_and_leaves_other_two_untouched(self):
        status, overview, trade = payloads()
        http = FakeHttp({STATUS_URL: status, OVERVIEW_URL: overview, PRICE_URL: trade})
        discord = FakeDiscord(discord_channels())
        self.assertTrue(update_once(http, discord, "Stats"))
        self.assertEqual(len(discord.renames), 7)
        self.assertNotIn("7", [channel_id for channel_id, _name in discord.renames])
        self.assertNotIn("8", [channel_id for channel_id, _name in discord.renames])

    def test_source_failure_preserves_affected_names_but_updates_others(self):
        status, overview, _trade = payloads()
        http = FakeHttp({STATUS_URL: status, OVERVIEW_URL: overview, PRICE_URL: RuntimeError("unavailable")})
        discord = FakeDiscord(discord_channels())
        self.assertFalse(update_once(http, discord, "Stats"))
        changed_ids = {channel_id for channel_id, _name in discord.renames}
        self.assertEqual(changed_ids, {"0", "1", "2", "3", "4"})

    def test_dry_run_does_not_rename_channels(self):
        status, overview, trade = payloads()
        http = FakeHttp({STATUS_URL: status, OVERVIEW_URL: overview, PRICE_URL: trade})
        discord = FakeDiscord(discord_channels())
        self.assertTrue(update_once(http, discord, "Stats", dry_run=True))
        self.assertEqual(discord.renames, [])

    def test_stale_wartnode_response_is_not_published(self):
        status, overview, trade = payloads()
        status["meta"] = {"stale": True}
        names, errors = channel_names(status, overview, trade)
        self.assertNotIn("Height", names)
        self.assertNotIn("Hashrate", names)
        self.assertIn("Price", names)
        self.assertEqual(len(errors), 2)

    def test_fresh_unsynced_head_cannot_replace_height_or_hashrate(self):
        status, overview, trade = payloads()
        for synced in (False, None):
            with self.subTest(synced=synced):
                status["data"]["head"]["synced"] = synced
                names, errors = channel_names(status, overview, trade)
                self.assertEqual(set(names), {"Accounts", "Transactions", "Supply", "Price", "Marketcap"})
                self.assertTrue(errors)

    def test_incomplete_or_missing_replay_cannot_set_accounting_totals(self):
        status, overview, trade = payloads()
        for replay in ({"complete": False, "height": 1000}, {}):
            with self.subTest(replay=replay):
                overview["meta"]["replay"] = replay
                names, errors = channel_names(status, overview, trade)
                self.assertEqual(set(names), {"Height", "Hashrate", "Price"})
                self.assertTrue(errors)

    def test_malformed_comma_price_cannot_set_price_or_marketcap(self):
        status, overview, trade = payloads()
        for price in ("0,0236", "0,123", "12,34.56"):
            with self.subTest(price=price):
                trade["price"] = price
                names, errors = channel_names(status, overview, trade)
                self.assertEqual(set(names), {"Height", "Hashrate", "Accounts", "Transactions", "Supply"})
                self.assertTrue(errors)


def json_response(payload):
    return io.BytesIO(json.dumps(payload).encode())


def rate_limit(url, headers, body):
    return HTTPError(url, 429, "Too Many Requests", headers, json_response(body))


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.http = HttpClient()
        self.discord = DiscordClient(self.http, Config("test-token", DEFAULT_GUILD_ID, "Stats", 60))
        self.guild_channels = f"{DISCORD_API}/guilds/{DEFAULT_GUILD_ID}/channels"
        status, overview, trade = payloads()
        self.responses = {
            STATUS_URL: status, OVERVIEW_URL: overview, PRICE_URL: trade,
            self.guild_channels: discord_channels(),
        }

    def reply(self, request):
        if request.get_method() == "PATCH":
            return json_response({})
        return json_response(self.responses[request.full_url])

    def test_global_limit_stops_batch_and_persists_until_deadline(self):
        writes = []

        def respond(request, timeout):
            if request.get_method() == "PATCH":
                writes.append(request.full_url)
                if len(writes) == 1:
                    raise rate_limit(request.full_url, {}, {"global": True, "retry_after": 90.5})
            return self.reply(request)

        with patch("warthog_stats.urlopen", side_effect=respond) as send, \
             patch("warthog_stats.time.monotonic", return_value=1000) as clock:
            self.assertFalse(update_once(self.http, self.discord, "Stats"))
            self.assertEqual(len(writes), 1)
            clock.return_value += 60
            sent = send.call_count
            with self.assertRaises(RateLimited):
                self.discord.channels()
            self.assertEqual(send.call_count, sent)
            self.assertEqual(self.http.request_json(PRICE_URL), self.responses[PRICE_URL])
            clock.return_value += 30.5
            self.assertTrue(update_once(self.http, self.discord, "Stats"))
            self.assertEqual(len(writes), 8)

            for call in send.call_args_list:
                request = call.args[0]
                if request.full_url.startswith(DISCORD_API):
                    self.assertRegex(request.get_header("User-agent"), r"^DiscordBot \(https://[^, ]+, [^)]+\)")
                    self.assertEqual(request.get_header("Authorization"), "Bot test-token")
                else:
                    self.assertIsNone(request.get_header("Authorization"))

    def test_route_limit_only_defers_the_affected_channel(self):
        limited_url = f"{DISCORD_API}/channels/1"
        with patch("warthog_stats.time.monotonic", return_value=0) as clock, \
             patch("warthog_stats.urlopen", side_effect=[
                 rate_limit(limited_url, {"Retry-After": "120"}, {}),
                 json_response({}), json_response({}),
             ]) as send:
            with self.assertRaises(RateLimited):
                self.discord.rename("1", "Height: 42")
            self.discord.rename("2", "Accounts: 42")
            clock.return_value = 119
            with self.assertRaises(RateLimited):
                self.discord.rename("1", "Height: 43")
            self.assertEqual(send.call_count, 2)
            clock.return_value = 120
            self.discord.rename("1", "Height: 44")
            self.assertEqual(send.call_count, 3)

    def test_short_retries_preserve_global_cooldown_from_last_attempt(self):
        url = self.guild_channels
        errors = [
            rate_limit(url, {"Retry-After": "1"}, {"retry_after": 1.5}),
            rate_limit(url, {"Retry-After": "2"}, {}),
            rate_limit(url, {"Retry-After": "10", "X-RateLimit-Global": "true"}, {}),
        ]
        with patch("warthog_stats.time.monotonic", return_value=100) as clock, \
             patch("warthog_stats.urlopen", side_effect=errors) as send:
            waits = []

            def wait(seconds):
                waits.append(seconds)
                clock.return_value += seconds
                return False

            with patch.object(self.http.stopped, "wait", side_effect=wait):
                with self.assertRaises(RateLimited):
                    self.discord.channels()
            self.assertEqual(waits, [1.5, 2])
            with self.assertRaises(RateLimited):
                self.discord.rename("1", "Height: 42")
            self.assertEqual(send.call_count, 3)

    def test_stop_during_retry_wait_aborts_without_another_request(self):
        stopped = threading.Event()
        http = HttpClient(stopped=stopped)

        def stop_during_wait(_seconds):
            stopped.set()
            return True

        error = rate_limit(STATUS_URL, {"Retry-After": "30"}, {})
        with patch("warthog_stats.urlopen", side_effect=error) as send, \
             patch.object(stopped, "wait", side_effect=stop_during_wait):
            with self.assertRaises(StopRequested):
                http.request_json(STATUS_URL)
            send.assert_called_once()

    def test_stop_signal_prevents_first_or_subsequent_renames(self):
        first_rename = f"{DISCORD_API}/channels/0"
        for stop_at, expected_writes in ((STATUS_URL, []), (first_rename, [first_rename])):
            with self.subTest(stop_at=stop_at):
                handlers = {}
                requests = []
                writes = []

                def respond(request, timeout):
                    requests.append(request.full_url)
                    if request.get_method() == "PATCH":
                        writes.append(request.full_url)
                    if request.full_url == stop_at:
                        handlers[signal.SIGTERM](signal.SIGTERM, None)
                    return self.reply(request)

                with (
                    patch.dict(os.environ, {"DISCORD_BOT_TOKEN": "test-token"}, clear=True),
                    patch.object(sys, "argv", ["warthog_stats.py", "--once"]),
                    patch("warthog_stats.logging.basicConfig"),
                    patch("warthog_stats.signal.signal", side_effect=handlers.__setitem__),
                    patch("warthog_stats.urlopen", side_effect=respond),
                ):
                    self.assertNotEqual(main(), 0)
                self.assertEqual(requests[-1], stop_at)
                self.assertEqual(writes, expected_writes)


if __name__ == "__main__":
    unittest.main()
