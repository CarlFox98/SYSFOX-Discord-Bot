"""
SYSFOX :: feed sources

Pure-ish data fetching, kept separate from Discord concerns:

  * TwitchClient - app-access-token auth, live-stream check, recent clips.
  * YouTubeClient - RSS feed, with the YouTube Data API as an optional backup,
    + Shorts detection via URL probe.

Every method raises on failure; the callers translate those into health-tracker
signals. YouTube's RSS endpoint and the /shorts/ probe both 404 intermittently
from datacenter IPs, which is why the YouTube loop tolerates more consecutive
failures before flagging degraded (see config thresholds).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

import aiohttp
import feedparser

log = logging.getLogger("sysfox")

HELIX = "https://api.twitch.tv/helix"
OAUTH_TOKEN_URL = "https://id.twitch.tv/oauth2/token"
YOUTUBE_PLAYLIST_ITEMS = "https://www.googleapis.com/youtube/v3/playlistItems"

# Waits between tries when the YouTube feed fails. It often flips between 404,
# 500 and 200 within seconds, so a quick second look usually works.
FEED_RETRY_DELAYS = (2, 5)


@dataclass
class Stream:
    id: str
    title: str
    game_name: str
    started_at: str
    thumbnail_url: str
    login: str
    viewer_count: int = 0

    @property
    def url(self) -> str:
        return f"https://twitch.tv/{self.login}"


@dataclass
class Clip:
    id: str
    title: str
    url: str
    thumbnail_url: str
    creator_name: str
    created_at: str


@dataclass
class Video:
    id: str
    title: str
    url: str
    published: str
    thumbnail_url: str
    is_short: bool = False


class TwitchClient:
    def __init__(self, client_id: str, client_secret: str, login: str) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._login = login
        self._token: str | None = None
        self._token_expiry: float = 0.0
        self._broadcaster_id: str | None = None

    def _headers(self) -> dict[str, str]:
        return {
            "Client-ID": self._client_id,
            "Authorization": f"Bearer {self._token}",
        }

    async def _ensure_token(self, session: aiohttp.ClientSession, *, force: bool = False) -> None:
        # Refresh a minute before expiry to avoid edge-of-expiry 401s.
        if not force and self._token and time.time() < self._token_expiry - 60:
            return
        params = {
            "client_id": self._client_id,
            "client_secret": self._client_secret,
            "grant_type": "client_credentials",
        }
        # In the body, not the URL: aiohttp errors print the URL, and those errors
        # end up in the alert channel. FeedError keeps the rest out of them too.
        try:
            async with session.post(OAUTH_TOKEN_URL, data=params) as resp:
                if resp.status >= 400:
                    raise FeedError(f"Twitch login returned HTTP {resp.status}")
                data = await resp.json()
        except asyncio.TimeoutError as exc:
            raise FeedError("Twitch login timed out") from exc
        except aiohttp.ClientError as exc:
            raise FeedError(f"Twitch login network error: {type(exc).__name__}") from exc
        self._token = data["access_token"]
        self._token_expiry = time.time() + int(data.get("expires_in", 3600))


    async def _get_json(
        self, session: aiohttp.ClientSession, url: str, *, params: dict
    ) -> dict:
        """GET a Helix endpoint; on 401 (revoked/rotated token) refresh once and retry."""
        await self._ensure_token(session)
        try:
            async with session.get(url, headers=self._headers(), params=params) as resp:
                if resp.status == 401:
                    await self._ensure_token(session, force=True)
                    async with session.get(
                        url, headers=self._headers(), params=params
                    ) as retry:
                        return await self._read(retry)
                return await self._read(resp)
        except asyncio.TimeoutError as exc:
            raise FeedError("Twitch API timed out") from exc
        except aiohttp.ClientError as exc:
            raise FeedError(f"Twitch API network error: {type(exc).__name__}") from exc

    @staticmethod
    async def _read(resp: aiohttp.ClientResponse) -> dict:
        if resp.status >= 400:
            raise FeedError(f"Twitch API returned HTTP {resp.status}")
        return await resp.json()

    async def _ensure_broadcaster_id(self, session: aiohttp.ClientSession) -> str:
        if self._broadcaster_id:
            return self._broadcaster_id
        await self._ensure_token(session)
        data = await self._get_json(session, f"{HELIX}/users", params={"login": self._login})
        entries = data.get("data", [])
        if not entries:
            raise FeedError(f"Twitch user not found: {self._login}")
        self._broadcaster_id = entries[0]["id"]
        return self._broadcaster_id

    async def get_live_stream(self, session: aiohttp.ClientSession) -> Stream | None:
        """Return the current live Stream, or None if the channel is offline."""
        await self._ensure_token(session)
        data = await self._get_json(session, f"{HELIX}/streams", params={"user_login": self._login})
        entries = data.get("data", [])
        if not entries:
            return None
        s = entries[0]
        if s.get("type") != "live":
            return None
        thumb = (s.get("thumbnail_url") or "").replace("{width}", "1280").replace(
            "{height}", "720"
        )
        return Stream(
            id=s["id"],
            title=s.get("title", "Live now"),
            game_name=s.get("game_name", ""),
            started_at=s.get("started_at", ""),
            thumbnail_url=thumb,
            login=self._login,
            viewer_count=int(s.get("viewer_count") or 0),
        )

    async def get_vod_url(self, session: aiohttp.ClientSession, stream_id: str) -> str | None:
        """Return the VOD (past broadcast) URL for a stream, or None if VODs are
        off or Twitch hasn't listed it yet."""
        broadcaster_id = await self._ensure_broadcaster_id(session)
        data = await self._get_json(
            session,
            f"{HELIX}/videos",
            params={"user_id": broadcaster_id, "type": "archive", "first": "5"},
        )
        for v in data.get("data", []):
            if str(v.get("stream_id")) == str(stream_id) and v.get("url"):
                return v["url"]
        return None

    async def get_recent_clips(
        self, session: aiohttp.ClientSession, *, first: int = 100
    ) -> list[Clip]:
        """Clips from the last 24 hours, newest first."""
        broadcaster_id = await self._ensure_broadcaster_id(session)
        await self._ensure_token(session)
        # Twitch lists the most viewed clips first, so a small page would hide
        # brand new ones on a busy day. Ask for the most it allows, sort below.
        started = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 24 * 3600)
        )
        data = await self._get_json(
            session,
            f"{HELIX}/clips",
            params={
                "broadcaster_id": broadcaster_id,
                "first": str(first),
                "started_at": started,
            },
        )
        clips: list[Clip] = []
        for c in data.get("data", []):
            clips.append(
                Clip(
                    id=c["id"],
                    title=c.get("title", "Untitled clip"),
                    url=c.get("url", ""),
                    thumbnail_url=c.get("thumbnail_url", ""),
                    creator_name=c.get("creator_name", "someone"),
                    created_at=c.get("created_at", ""),
                )
            )
        clips.sort(key=lambda c: c.created_at, reverse=True)
        return clips


class FeedError(RuntimeError):
    """A feed fetch failed. The message is short enough to show in Discord."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


class YouTubeClient:
    def __init__(self, feed_url: str, *, channel_id: str = "", api_key: str = "") -> None:
        self._feed_url = feed_url
        self._api_key = api_key
        # A channel's uploads playlist has the channel's ID with UC swapped for UU.
        self._uploads_id = f"UU{channel_id[2:]}" if channel_id.startswith("UC") else ""
        # True when the last successful check had to use the backup.
        self.used_backup = False

    @property
    def has_backup(self) -> bool:
        return bool(self._api_key and self._uploads_id)

    async def get_recent_videos(
        self,
        session: aiohttp.ClientSession,
        *,
        limit: int = 10,
        should_probe: Callable[[str], bool] | None = None,
    ) -> list[Video]:
        """Fetch the latest uploads and classify each one as Short or video.

        Reads the RSS feed, and falls back to the YouTube Data API if the feed is
        down and an API key is set.

        Only entries for which ``should_probe(video_id)`` is true get the
        /shorts/ probe. Callers pass "not seen yet", so a healthy poll makes ONE
        request instead of one per feed entry (the old behaviour made 11 requests
        every 5 minutes from a shared datacenter IP, which got rate-limited).

        Raises a short, readable error on network/parse failure so the caller
        can count it toward the YouTube degradation threshold.
        """
        try:
            uploads = await self._uploads_from_feed(session)
            self.used_backup = False
        except FeedError as feed_exc:
            if not self.has_backup:
                raise
            try:
                uploads = await self.uploads_from_api(session)
            except FeedError as api_exc:
                raise FeedError(f"{feed_exc}. Backup failed too: {api_exc}") from api_exc
            self.used_backup = True

        videos: list[Video] = []
        for vid, title, published in uploads[:limit]:
            probe = should_probe(vid) if should_probe is not None else True
            is_short = await self._is_short(session, vid) if probe else False
            videos.append(
                Video(
                    id=vid,
                    title=title,
                    url=f"https://www.youtube.com/watch?v={vid}",
                    published=published,
                    thumbnail_url=f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                    is_short=is_short,
                )
            )
        return videos

    async def _uploads_from_feed(self, session: aiohttp.ClientSession) -> list[tuple[str, str, str]]:
        """(video id, title, published) for each entry in the RSS feed, newest first."""
        parsed = feedparser.parse(await self._fetch_feed(session))
        if parsed.bozo and not parsed.entries:
            raise FeedError("YouTube feed did not parse and had no entries")
        uploads = []
        for entry in parsed.entries:
            vid = getattr(entry, "yt_videoid", None) or entry.get("id", "").split(":")[-1]
            if vid:
                uploads.append((vid, entry.get("title", "New upload"), entry.get("published", "")))
        return uploads

    async def uploads_from_api(self, session: aiohttp.ClientSession) -> list[tuple[str, str, str]]:
        """Same as _uploads_from_feed, from the YouTube Data API. One call costs
        1 of the 10,000 free quota units a day."""
        params = {
            "part": "snippet,contentDetails",
            "playlistId": self._uploads_id,
            # The most one call allows. Private videos take up places in the list.
            "maxResults": "50",
        }
        # The key goes in a header, not the URL, so it can't end up in an error
        # message or a log line.
        headers = {"X-Goog-Api-Key": self._api_key}
        try:
            async with session.get(YOUTUBE_PLAYLIST_ITEMS, params=params, headers=headers) as resp:
                if resp.status in (400, 401, 403):
                    raise FeedError(
                        f"YouTube API returned HTTP {resp.status} (bad key, API not enabled, or out of quota)"
                    )
                if resp.status >= 400:
                    raise FeedError(f"YouTube API returned HTTP {resp.status}")
                data = await resp.json()
        except asyncio.TimeoutError as exc:
            raise FeedError("YouTube API timed out") from exc
        except (aiohttp.ClientError, ValueError) as exc:
            raise FeedError(f"YouTube API error: {type(exc).__name__}") from exc

        uploads = []
        for item in data.get("items", []):
            details = item.get("contentDetails", {})
            # Private and deleted videos stay in the playlist without this date.
            if details.get("videoId") and details.get("videoPublishedAt"):
                title = item.get("snippet", {}).get("title") or "New upload"
                uploads.append((details["videoId"], title, details["videoPublishedAt"]))
        return sorted(uploads, key=lambda u: u[2], reverse=True)

    async def _fetch_feed(self, session: aiohttp.ClientSession) -> str:
        """Fetch the feed, retrying short blips. Rate limits (429) and timeouts
        aren't retried: more requests make the first worse, and the second has
        already waited long enough."""
        delays = iter(FEED_RETRY_DELAYS)
        while True:
            try:
                return await self._fetch_feed_once(session)
            except FeedError as exc:
                delay = next(delays, None)
                if not exc.retryable or delay is None:
                    raise
                await asyncio.sleep(delay)

    async def _fetch_feed_once(self, session: aiohttp.ClientSession) -> str:
        headers = {"User-Agent": "SYSFOX/1.0 (+https://github.com/CarlFox98)"}
        try:
            async with session.get(self._feed_url, headers=headers) as resp:
                if resp.status >= 400:
                    raise FeedError(
                        f"YouTube feed returned HTTP {resp.status}",
                        retryable=resp.status == 404 or resp.status >= 500,
                    )
                return await resp.text()
        except asyncio.TimeoutError as exc:
            raise FeedError("YouTube feed timed out") from exc
        except aiohttp.ClientError as exc:
            raise FeedError(
                f"YouTube feed network error: {type(exc).__name__}", retryable=True
            ) from exc

    async def _is_short(self, session: aiohttp.ClientSession, video_id: str) -> bool:
        """A video is a Short if its /shorts/ URL resolves without redirecting to
        /watch. This probe can 404/throttle from datacenter IPs, so an unclear
        answer is retried. If it stays unclear we treat it as a normal video so a
        notification is never lost.
        """
        url = f"https://www.youtube.com/shorts/{video_id}"
        headers = {"User-Agent": "Mozilla/5.0 (compatible; SYSFOX/1.0)"}
        for delay in (*FEED_RETRY_DELAYS, None):
            try:
                async with session.get(
                    url, headers=headers, allow_redirects=False
                ) as resp:
                    if resp.status == 200:
                        return True
                    location = resp.headers.get("Location", "")
                    if 300 <= resp.status < 400 and "/watch" in location.split("?")[0]:
                        return False
                    answer = f"HTTP {resp.status} {location.split('?')[0]}".strip()
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                answer = type(exc).__name__
            if delay is not None:
                await asyncio.sleep(delay)
        log.warning("Can't tell if %s is a Short (%s), treating it as a video", video_id, answer)
        return False
