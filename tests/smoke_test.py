"""
SYSFOX smoke test (runs in CI on every push and pull request).

Boots every cog the same way main.py does, but never connects to Discord,
Twitch or YouTube. Catches the mistakes that would otherwise only show up
when the host restarts the bot: import errors, bad slash command
definitions, broken embed builders, and config parsing problems.

Run it locally with:  python tests/smoke_test.py
"""

from __future__ import annotations

import asyncio
import dataclasses
import os
import sys
import tempfile
import time
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

TMP = tempfile.mkdtemp(prefix="sysfox-smoke-")

# Dummy values for every required setting. Nothing here is a real secret.
os.environ.update(
    {
        "DISCORD_TOKEN": "smoke-test-token",
        "GUILD_ID": "1",
        "TWITCH_CLIENT_ID": "x",
        "TWITCH_CLIENT_SECRET": "x",
        "TWITCH_LOGIN": "NeoTheFox98",
        "YOUTUBE_CHANNEL_ID": "UCIJQfv1gmlQrdtmIyq170_g",
        "LIVE_CHANNEL_ID": "11",
        "CLIPS_CHANNEL_ID": "12",
        "VIDEOS_CHANNEL_ID": "13",
        "SHORTS_CHANNEL_ID": "14",
        "PANEL_CHANNEL_ID": "15",
        "ALERT_CHANNEL_ID": "16",
        "LIVE_ROLE_ID": "21",
        "CLIPS_ROLE_ID": "22",
        "VIDEOS_ROLE_ID": "23",
        "SHORTS_ROLE_ID": "24",
        "STATE_PATH": os.path.join(TMP, "state.json"),
        "GIVEAWAY_PATH": os.path.join(TMP, "giveaways.json"),
    }
)

import aiohttp  # noqa: E402
import discord  # noqa: E402
from aiohttp import web  # noqa: E402

import feeds  # noqa: E402
import main as main_module  # noqa: E402
import resilience  # noqa: E402
import storage  # noqa: E402
from config import Config  # noqa: E402
from cogs import giveaways as gw  # noqa: E402
from cogs.admin import AdminCog  # noqa: E402
from cogs.notifications import NotificationsCog, _digest_time, _fmt_duration  # noqa: E402
from cogs.panel import PanelCog, RolePanel  # noqa: E402
from cogs.streamtools import StreamToolsCog  # noqa: E402
from main import SysfoxBot  # noqa: E402

EXPECTED_COMMANDS = {
    "status", "testnotify", "postpanel", "reboot", "ping", "config", "state",
    "guilds", "delay", "cancelstream", "digest", "giveaway",
}

failures: list[str] = []


def check(cond: bool, what: str) -> None:
    print(("  ok    " if cond else "  FAIL  ") + what)
    if not cond:
        failures.append(what)


def embed_ok(embed: discord.Embed, what: str) -> None:
    check(len(embed) <= 6000 and len(embed.fields) <= 25, f"{what} fits Discord's limits")
    for f in embed.fields:
        if not (f.name and f.value) or len(f.name) > 256 or len(f.value) > 1024:
            check(False, f"{what}: field {f.name!r} is empty or too long")


class FakeResponse:
    """Just enough of an aiohttp response for feeds.py and discord.py's errors."""

    def __init__(self, status: int, text: str = "", data: dict | None = None, location: str = "") -> None:
        self.headers = {"Location": location} if location else {}
        self.status, self.reason, self._text, self._data = status, "smoke test", text, data

    async def json(self) -> dict | None:
        return self._data

    async def text(self) -> str:
        return self._text

    async def __aenter__(self) -> "FakeResponse":
        return self

    async def __aexit__(self, *exc) -> None:
        return None


class FakeSession:
    """Answers each GET with the next status in the list."""

    def __init__(self, *statuses: int) -> None:
        self.statuses, self.calls = list(statuses), 0

    def get(self, *_args, **_kwargs) -> FakeResponse:
        self.calls += 1
        return FakeResponse(self.statuses.pop(0), "<feed xmlns='http://www.w3.org/2005/Atom'></feed>")


class FakeChannel(discord.abc.Messageable):
    """Raises each queued error in turn, then accepts the message."""

    def __init__(self, *errors: Exception) -> None:
        self.errors, self.sent = list(errors), []
        self.edit_errors: list[Exception] = []
        self.edits: list[dict] = []

    async def send(self, **kwargs) -> object:
        self.sent.append(kwargs)
        if self.errors:
            raise self.errors.pop(0)
        return SimpleNamespace(id=len(self.sent), jump_url="https://discord.com/x")

    def get_partial_message(self, _id: int) -> SimpleNamespace:
        return SimpleNamespace(edit=self.edit)

    async def edit(self, **kwargs) -> None:
        self.edits.append(kwargs)
        if self.edit_errors:
            raise self.edit_errors.pop(0)


def discord_error(cls: type, status: int) -> discord.HTTPException:
    return cls(FakeResponse(status), "upstream connect error")


async def check_retries(notif: NotificationsCog) -> None:
    """Short outages get retried quietly; alerts say what really went wrong."""
    resilience.RETRY_DELAYS = (0, 0, 0)
    feeds.FEED_RETRY_DELAYS = (0, 0)
    real_channel = notif._channel
    embed = discord.Embed(title="x")

    async def post(*errors: Exception) -> tuple[object, FakeChannel, FakeChannel]:
        target, alerts = FakeChannel(*errors), FakeChannel()
        notif._post_alerted.clear()
        notif._channel = lambda cid: alerts if cid == notif.config.alert_channel_id else target
        return await notif._post(12, 22, embed), target, alerts

    try:
        msg, target, alerts = await post(e503())
        check(msg is not None and len(target.sent) == 2 and not alerts.sent, "a single 503 is retried with no alert")
        nonces = [k.get("nonce") for k in target.sent]
        check(nonces[0] is not None and len(set(nonces)) == 1 and len(str(nonces[0])) <= 25,
              "retries share one nonce, so Discord drops duplicates")
        _, again, _ = await post()
        check(again.sent[0].get("nonce") != nonces[0], "separate posts get separate nonces")

        msg, target, alerts = await post(*(e503() for _ in range(4)))
        text = alerts.sent[0]["embed"].description if alerts.sent else ""
        check(msg is None and len(target.sent) == 4 and len(alerts.sent) == 1, "a lasting 503 gives up and alerts once")
        check("503" in text and "permissions" not in text, "a 503 alert doesn't blame permissions")

        msg, target, alerts = await post(discord_error(discord.Forbidden, 403))
        text = alerts.sent[0]["embed"].description if alerts.sent else ""
        check(msg is None and len(target.sent) == 1 and "permissions" in text, "a 403 alerts right away about permissions")
    finally:
        notif._channel = real_channel

    async def poll(*statuses: int) -> tuple[bool, int]:
        session = FakeSession(*statuses)
        try:
            await notif.youtube.get_recent_videos(session)
            return True, session.calls
        except feeds.FeedError:
            return False, session.calls

    check(await poll(200) == (True, 1), "a healthy YouTube check makes one request")
    check(await poll(404, 500, 200) == (True, 3), "a YouTube blip is retried")
    check(await poll(404, 404, 404) == (False, 3), "a lasting YouTube failure still counts as failed")
    check(await poll(429) == (False, 1), "a YouTube rate limit is not retried")


class FakeYouTube:
    """A feed that always answers ``feed`` and an API that always answers ``api``."""

    def __init__(self, feed: int, api: int, items: list[dict] | None = None) -> None:
        self.feed, self.api, self.items, self.api_calls = feed, api, items or [], []

    def get(self, url: str, **kwargs) -> FakeResponse:
        if url == feeds.YOUTUBE_PLAYLIST_ITEMS:
            self.api_calls.append((url, kwargs))
            return FakeResponse(self.api, data={"items": self.items})
        if "/shorts/" in url:
            return FakeResponse(303, location="https://www.youtube.com/watch?v=x")
        return FakeResponse(self.feed, "<feed xmlns='http://www.w3.org/2005/Atom'></feed>")


def api_item(vid: str, title: str, age: float | None) -> dict:
    details = {"videoId": vid}
    if age is not None:
        details["videoPublishedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age))
    return {"snippet": {"title": title}, "contentDetails": details}


async def check_youtube_backup(notif: NotificationsCog) -> None:
    """The YouTube API steps in when the feed is down, and only then."""
    feeds.FEED_RETRY_DELAYS = (0, 0)
    real = notif.youtube, notif.session, notif._post
    posted: list[str] = []

    async def fake_post(_channel, _role, embed: discord.Embed) -> object:
        posted.append(embed.fields[0].value)
        return object()

    async def poll(session: FakeYouTube, key: str = "test-key") -> object:
        notif.youtube = feeds.YouTubeClient(
            notif.config.youtube_feed_url, channel_id=notif.config.youtube_channel_id, api_key=key
        )
        notif.session = session
        notif._reset_stats()
        notif._backup_error, notif._backup_tested_at = "", None
        await notif.youtube_loop.coro(notif)
        return next(f.value for f in notif.build_digest().fields if f.name == "YouTube")

    notif._post = fake_post
    notif.state.set_primed("youtube")
    items = [
        api_item("old", "Old upload", 30 * 86400),
        api_item("hidden", "Private video", None),
        api_item("first", "First", 7200),
        api_item("second", "Second", 3600),
    ]
    try:
        session = FakeYouTube(404, 200, items)
        report = await poll(session)
        check(posted == ["First", "Second"], f"backup posts new uploads in order, skips old and private ones ({posted})")
        check("1/1" in report and "backup used 1x" in report, "a check saved by the backup counts as OK")
        url, kwargs = session.api_calls[0]
        check("test-key" not in url + str(kwargs.get("params")) and "test-key" in str(kwargs.get("headers")),
              "the API key is sent in a header, never in the URL")
        check(kwargs["params"]["playlistId"] == "UUIJQfv1gmlQrdtmIyq170_g", "backup reads the uploads playlist")
        await poll(FakeYouTube(404, 200, items))
        check(len(posted) == 2, "backup never announces a video twice")

        session = FakeYouTube(404, 200, items)
        report = await poll(session, key="")
        check("0/1" in report and not session.api_calls and "backup" not in report, "without a key it's RSS only")
        report = await poll(FakeYouTube(404, 403))
        check("0/1" in report and "HTTP 403" in notif.h_youtube.last_error, "both sources down counts as failed")
        check("test-key" not in notif.h_youtube.last_error, "the key never shows up in an error")

        check("not working" in notif.backup_status(), "and the backup isn't reported as ready")

        session = FakeYouTube(200, 403)
        report = await poll(session)
        check("1/1" in report and "🟡" in report and "not working" in report, "a bad key shows up while the feed is fine")
        await notif.youtube_loop.coro(notif)
        check(len(session.api_calls) == 1, "a healthy feed only tests the backup about once a day")
        report = await poll(FakeYouTube(200, 200))
        check("🟢" in report and "backup ready" in report, "a working key shows as ready")
        check("test-key" not in repr(dataclasses.replace(notif.config, youtube_api_key="test-key")),
              "printing the config doesn't show the key")
    finally:
        notif.youtube, notif.session, notif._post = real


def e503() -> discord.HTTPException:
    return discord_error(discord.DiscordServerError, 503)


async def check_outages(notif: NotificationsCog) -> None:
    """Loops survive surprises, and a lost alert or edit gets another go."""
    real = notif._channel, notif.twitch
    alerts, live = FakeChannel(), FakeChannel()
    notif._channel = lambda cid: alerts if cid == notif.config.alert_channel_id else live

    async def offline(_session) -> None:
        return None

    async def explode(_session) -> list:
        return [None]  # not a clip: breaks the loop body after the fetch

    async def no_vod(_session, _id) -> None:
        return None

    notif.twitch = SimpleNamespace(get_live_stream=offline, get_recent_clips=explode, get_vod_url=no_vod)
    try:
        notif.state.set_primed("clips")
        await notif.clips_loop.coro(notif)
        await notif.clips_loop.coro(notif)
        check(len(alerts.sent) == 1 and "Unexpected Error" in alerts.sent[0]["embed"].title,
              "a surprise error doesn't kill a loop, and alerts once")

        def clip(cid: str, age: float) -> feeds.Clip:
            created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age))
            return feeds.Clip(cid, cid, "https://x", "", "someone", created)

        async def clips(_session) -> list:
            return [clip("fresh", 60), clip("hours old", 9000)]

        notif.twitch.get_recent_clips = clips
        notif.state._data["primed"].pop("all_clips", None)
        await notif.clips_loop.coro(notif)
        await notif.clips_loop.coro(notif)
        titles = [k["embed"].fields[0].value for k in live.sent]
        check(titles == ["fresh"], f"upgrading doesn't ping a backlog of clips ({titles})")

        alerts.sent.clear()
        alerts.errors = [discord_error(discord.Forbidden, 403)]
        health = notif.tracker.register("smoke", 1)
        for _ in range(3):
            await notif._report(health, ok=False, error="x")
        check(len(alerts.sent) == 2, "an outage warning that couldn't be posted is tried again, then sent once")

        notif.state.set_live(5, "s1")
        notif._offline_streak = 0
        live.edit_errors = [e503() for _ in range(4)]
        for _ in range(3):
            await notif.live_loop.coro(notif)
        check(notif.state.live_stream_id == "s1", "a failed 'stream ended' edit keeps the post tracked")
        await notif.live_loop.coro(notif)
        check(notif.state.live_stream_id is None and "Ended" in live.edits[-1]["embed"].title,
              "and is finished on the next check")

        notif.state.set_live(5, "s1")
        notif._last_ended = None
        notif._offline_streak, notif._offline_since = 9, time.time() - 86400
        check(notif._reconnect_target("s1") is None, "yesterday's stuck post is not reused for a new stream")
    finally:
        notif._offline_streak = 0
        notif.state.set_live(None, None)
        notif._channel, notif.twitch = real


async def check_feeds() -> None:
    """Twitch errors never carry secrets, and Shorts detection retries."""

    class Session:
        def __init__(self, *answers) -> None:
            self.answers, self.urls = list(answers), []

        def get(self, url: str, **_kwargs):
            self.urls.append(url)
            answer = self.answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

    hits: list[str] = []

    async def deny(request):
        hits.append(str(request.url))
        return web.Response(status=503)

    app = web.Application()
    app.router.add_post("/token", deny)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    real_url = feeds.OAUTH_TOKEN_URL
    feeds.OAUTH_TOKEN_URL = f"http://127.0.0.1:{runner.addresses[0][1]}/token"
    try:
        async with aiohttp.ClientSession() as session:
            try:
                await feeds.TwitchClient("id", "TOPSECRET", "x").get_live_stream(session)
                error = ""
            except Exception as exc:  # noqa: BLE001
                error = repr(exc) + str(exc)
        check("503" in error and "TOPSECRET" not in error + hits[0], "a Twitch login outage doesn't leak the secret")
    finally:
        feeds.OAUTH_TOKEN_URL = real_url
        await runner.cleanup()

    yt = feeds.YouTubeClient("https://example.com")
    watch = FakeResponse(303, location="https://www.youtube.com/watch?v=x")
    consent = FakeResponse(302, location="https://consent.youtube.com/m?continue=https://www.youtube.com/watch")
    check(await yt._is_short(Session(asyncio.TimeoutError(), FakeResponse(429), FakeResponse(200)), "v"),
          "an unclear Shorts check is retried")
    session = Session(watch)
    check(not await yt._is_short(session, "v") and len(session.urls) == 1, "a clear 'not a Short' isn't")
    session = Session(consent, consent, consent)
    check(not await yt._is_short(session, "v") and len(session.urls) == 3, "a consent page isn't a clear answer")

    twitch = feeds.TwitchClient("id", "secret", "x")
    twitch._broadcaster_id, twitch._token, twitch._token_expiry = "1", "t", time.time() + 9999
    data = {"data": [{"id": "popular", "created_at": "2026-01-01T00:00:00Z"}, {"id": "new", "created_at": "2026-01-02T00:00:00Z"}]}
    clips = await twitch.get_recent_clips(Session(FakeResponse(200, data=data)))
    check([c.id for c in clips] == ["new", "popular"], "clips are sorted by date, not by views")


class FakeInteraction:
    def __init__(self, user) -> None:
        self.user, self.deferred, self.replies = user, False, []
        self.response = SimpleNamespace(defer=self._defer)
        self.followup = SimpleNamespace(send=self._send)

    async def _defer(self, *, ephemeral: bool = False, **_kwargs) -> None:
        self.deferred = ephemeral

    async def _send(self, text: str, *, ephemeral: bool = False, **_kwargs) -> None:
        assert self.deferred and ephemeral, "replied before deferring, or in public"
        self.replies.append(text)


async def check_stream_commands(config: Config) -> None:
    channel = FakeChannel(e503())
    fake_bot = SimpleNamespace(get_channel=lambda _id: channel)
    cog = StreamToolsCog(fake_bot, config)
    it = FakeInteraction(None)
    await cog._announce(it, discord.Embed(title="x"), True)
    check(len(channel.sent) == 2 and "Posted" in it.replies[0], "/delay rides out a 503")


async def check_giveaways(bot: SysfoxBot) -> None:
    """An outage can't lose a prize, a winner, or the time to claim."""
    cog = gw.GiveawaysCog(SimpleNamespace(get_guild=lambda _id: None, get_user=lambda _id: dm, config=bot.config))
    cog.s.autostart_day, cog.s.autostart_hour = 1, 0
    post, log_ch, dm = FakeChannel(), FakeChannel(), FakeChannel()
    cog._channel = lambda cid: log_ch if cid == cog.s.log_channel_id else post

    cog.store.problem = "smoke.json could not be read"
    log_ch.errors = [discord_error(discord.Forbidden, 403)]
    await cog._tick_once()
    check(bool(cog.store.problem), "a lost data file warning is kept until it's posted")
    await cog._tick_once()
    check(not cog.store.problem and len(log_ch.sent) == 2, "and posted once")
    log_ch.sent.clear()

    cog.store.queue.append({"prize": "Game", "code": "CODE", "host_id": 1, "days": 1})
    cog.store.save()
    post.errors = [e503() for _ in range(8)]
    await cog._maybe_autostart()
    await cog._maybe_autostart()
    on_disk, _ = storage.load_json(cog.s.path)
    check(len(cog.store.queue) == 1 and on_disk["queue"][0]["code"] == "CODE" and not cog.store.giveaways,
          "a failed auto-start keeps the prize and its code")
    check(len(log_ch.sent) == 1, "a failing auto-start is logged once, not every minute")
    await cog._maybe_autostart()
    on_disk, _ = storage.load_json(cog.s.path)
    check(not cog.store.queue and not on_disk["queue"] and len(on_disk["giveaways"]) == 1,
          "it starts once Discord is back")

    g = cog.store.running()
    g["entrants"], g["ends_at"] = [7], 0
    post.errors = [e503() for _ in range(4)]
    dm.errors = [discord_error(discord.Forbidden, 403)]
    await cog._tick_once()
    check(g["status"] == "awaiting_claim" and g["announce_id"] is None, "a winner is drawn even if the post fails")
    g["winner_deadline"] = 1
    post.errors = [e503() for _ in range(4)]
    await cog._tick_once()
    check(g["winner_id"] == 7, "a winner who was never told isn't rerolled")
    await cog._tick_once()
    check(g["announce_id"] is not None and g["winner_deadline"] > time.time() + 3600,
          "the winner is announced later, with the full time to claim")
    sent = len(post.sent)
    await cog._tick_once()
    check(len(post.sent) == sent, "and only once")

    winner = FakeInteraction(SimpleNamespace(id=7))
    await cog.handle_claim(winner, g["id"])
    check("CODE" in winner.replies[0] and g["status"] == "claimed", "the winner gets the code")
    other = FakeInteraction(SimpleNamespace(id=8))
    await cog.handle_claim(other, g["id"])
    check("CODE" not in other.replies[0], "nobody else does")


    cog.store.queue.clear()
    result = await cog._start(prize="Unwon", code="KEEPME", fine_print="", days=3, host_id=1)
    result["started_at"] -= 3 * 86400
    result["ends_at"] = result["started_at"] + 3 * 86400
    cog.store.data["last_autostart"] = ""
    starts = len(cog.store.giveaways)
    await cog._tick_once()
    await cog._tick_once()
    on_disk, _ = storage.load_json(cog.s.path)
    check([(q["code"], q["days"]) for q in on_disk["queue"]] == [("KEEPME", 3)], "an unwon prize goes back in the queue")
    check(len(cog.store.giveaways) == starts, "and doesn't restart the same month")
    check("KEEPME" not in str([k.get("content") for k in log_ch.sent + post.sent]), "its code is never posted")
    dec, nov = gw.datetime(2026, 12, 5), gw.datetime(2026, 11, 5)
    check((gw.next_month(dec), gw.next_month(nov)) == ("2027-01", "2026-12"), "next month rolls over the year")
    queue = [{"not_before": "2027-01"}, {}]
    check((gw.next_queued(queue, "2026-12"), gw.next_queued(queue, "2027-01")) == (1, 0), "other prizes can go first")


def check_storage() -> None:
    path = os.path.join(TMP, "broken.json")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write('{"queue": [{"code": "CODE"')
    store = gw.GiveawayStore(path)
    store.save()
    kept = [f for f in os.listdir(TMP) if f.startswith("broken.json.unreadable-")]
    check(bool(store.problem) and len(kept) == 1, "an unreadable giveaway file is reported and kept")
    check("CODE" in open(os.path.join(TMP, kept[0]), encoding="utf-8").read(), "with its codes still in it")


def check_startup() -> None:
    """If Discord is down when the host starts the bot, it waits and tries again."""
    outcomes = [e503(), aiohttp.ClientConnectionError(), None]
    waits: list[float] = []

    class FakeBot:
        def __init__(self, _config) -> None:
            pass

        def run(self, *_args, **_kwargs) -> None:
            outcome = outcomes.pop(0)
            if outcome is not None:
                raise outcome

    real = main_module.SysfoxBot, main_module.time
    main_module.SysfoxBot, main_module.time = FakeBot, SimpleNamespace(sleep=waits.append)
    try:
        check(main_module.main() == 0 and waits == [15, 30], "startup waits out a Discord outage")
        outcomes[:] = [discord.LoginFailure("bad token")]
        check(main_module.main() == 1 and len(waits) == 2, "a rejected token stops right away")
    finally:
        main_module.SysfoxBot, main_module.time = real


async def run() -> None:
    config = Config.load()
    check(config.digest_hour == 9 and config.fail_threshold_youtube == 12, "config defaults load")
    check(_digest_time(config).tzinfo is not None, "digest time has a timezone")

    bot = SysfoxBot(config)
    async with aiohttp.ClientSession() as session:
        bot.session = session
        bot.add_view(RolePanel(config))
        await bot.add_cog(PanelCog(bot, config))
        await bot.add_cog(AdminCog(bot, config, bot.tracker))
        notif = NotificationsCog(bot, config, bot.state, bot.tracker, session)
        await bot.add_cog(notif)
        await bot.add_cog(StreamToolsCog(bot, config))
        await gw.setup_giveaways(bot)

        # --- slash commands -------------------------------------------------
        names = {c.name for c in bot.tree.get_commands()}
        check(EXPECTED_COMMANDS <= names, f"all slash commands registered (missing: {EXPECTED_COMMANDS - names or 'none'})")
        for cmd in bot.tree.get_commands():
            try:
                cmd.to_dict(bot.tree)
                ok = True
            except Exception as exc:  # noqa: BLE001
                ok = False
                print("        ", repr(exc))
            check(ok, f"/{cmd.name} serializes for Discord")
        for cog in (bot.get_cog("AdminCog"), bot.get_cog("StreamToolsCog"), notif, bot.get_cog("GiveawaysCog")):
            check(
                getattr(cog, "__discord_app_commands_error_handler__", None) is not None,
                f"{type(cog).__name__} has an app command error handler",
            )
        hidden = [c.name for c in bot.tree.get_commands() if c.default_permissions is None]
        check(not hidden, f"staff commands are hidden from members (visible: {hidden or 'none'})")

        # --- embeds ---------------------------------------------------------
        started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3 * 3600))
        stream = feeds.Stream(
            id="1", title="Smoke test stream", game_name="Satisfactory", started_at=started,
            thumbnail_url="https://example.com/t.jpg", login="NeoTheFox98", viewer_count=12,
        )
        embed_ok(notif.live_embed(stream, peak=20), "go-live embed")
        embed_ok(notif._live_embed_for(stream, {"started_at": started, "peak": 20}), "refreshed go-live embed")
        meta = {"title": "Smoke test stream", "game": "Satisfactory", "started_at": started, "peak": 20}
        ended = notif.ended_embed(meta=meta, vod_url="https://twitch.tv/videos/1")
        embed_ok(ended, "stream-ended embed")
        check(any(f.name == "Streamed for" and f.value.startswith("3h") for f in ended.fields), "stream duration is right")
        embed_ok(notif.ended_embed(""), "stream-ended embed with no details")
        embed_ok(notif.clip_embed(feeds.Clip("c", "Clip", "https://x", "", "someone", started)), "clip embed")
        embed_ok(notif.video_embed(feeds.Video("v", "Video", "https://x", started, "", True)), "short embed")

        # --- health tracking and the daily report ---------------------------
        for _ in range(3):
            await notif._report(notif.h_youtube, ok=False, error="YouTube feed returned HTTP 404")
        await notif._report(notif.h_youtube, ok=True)
        await notif._report(notif.h_live, ok=True)
        digest = notif.build_digest()
        embed_ok(digest, "daily report embed")
        yt = next(f for f in digest.fields if f.name == "YouTube")
        check("1/4" in yt.value and "15m" in yt.value, "daily report counts checks and the longest outage")
        check(_fmt_duration(3 * 3600 + 5 * 60) == "3h 5m", "duration formatting")

        # --- state ------------------------------------------------------------
        bot.state.set_live(123, "1")
        bot.state.set_live_meta(meta)
        stats = bot.state.stats()
        check(stats["live_stream_id"] == "1" and stats["file_bytes"] > 0, "/state reads real numbers")
        check(bot.state.live_meta.get("peak") == 20, "live details survive in state")

        # --- reconnect handling ----------------------------------------------
        check(notif._reconnect_target("1") == (123, bot.state.live_meta), "a stream that is still tracked gets reused")
        bot.state.set_live(None, None)
        notif._last_ended = (123, time.monotonic(), dict(meta))
        check(notif._reconnect_target(None) is not None, "a quick reconnect reuses the old post")
        notif._last_ended = (123, time.monotonic() - 3600, dict(meta))
        check(notif._reconnect_target(None) is None, "an old stream is not reused")

        # --- giveaway logic ---------------------------------------------------
        g = {"entrants": [1, 2, 3], "host_id": 3, "past_winners": [1]}
        check(gw.eligible_entrants(g) == [2], "giveaway excludes the host and past winners")
        check(gw.draw({"entrants": [], "host_id": 0}) is None, "giveaway with no entries has no winner")

        for cog_name in ("NotificationsCog", "GiveawaysCog"):
            await bot.remove_cog(cog_name)  # stops the background loops

        # --- retries --------------------------------------------------------
        # After the loops are stopped: these checks yield to the event loop, and
        # the loops can't run without a Discord login.
        await check_retries(notif)
        await check_youtube_backup(notif)
        await check_outages(notif)
        await check_feeds()
        await check_stream_commands(config)
        await check_giveaways(bot)
        check_storage()
        check_startup()

    await bot.health_server.stop()


asyncio.run(run())
if failures:
    print(f"\n{len(failures)} check(s) failed.")
    sys.exit(1)
print("\nAll smoke checks passed.")
