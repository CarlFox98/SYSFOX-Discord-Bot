"""
SYSFOX :: talking to Discord when Discord is having a bad minute

discord.py retries 500, 502, 504 and 524 by itself, but raises on the first 503
and on most dropped connections. Everything that posts or edits goes through
here, so one hiccup doesn't lose a ping, a giveaway or an alert.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

import aiohttp
import discord

log = logging.getLogger("sysfox")

T = TypeVar("T")

# Waits between tries.
RETRY_DELAYS = (2, 5, 10)

NETWORK_ERRORS = (aiohttp.ClientError, asyncio.TimeoutError, OSError)
# Everything a Discord call can raise that isn't a bug in SYSFOX.
DISCORD_ERRORS = (discord.HTTPException, *NETWORK_ERRORS)


def is_outage(exc: BaseException) -> bool:
    """True if trying again later could work without anyone changing anything."""
    if isinstance(exc, discord.HTTPException):
        return exc.status >= 500
    return isinstance(exc, NETWORK_ERRORS)


def describe(exc: BaseException) -> str:
    """Short text for an error. Network errors only give their type, because
    their full text can contain request URLs and headers."""
    if isinstance(exc, discord.HTTPException):
        return f"{exc.status} {str(exc.text)[:200]}".strip()
    return type(exc).__name__


def hint(exc: BaseException) -> str:
    """What to do about a failed post, or "" if there's nothing useful to say."""
    if isinstance(exc, discord.Forbidden):
        return "Check SYSFOX's permissions in that channel."
    if is_outage(exc):
        return "That's a connection problem or an outage on Discord's side, not a setting."
    return ""


async def with_retry(call: Callable[[], Awaitable[T]], what: str) -> T:
    """Run a Discord call, retrying 503s and dropped connections."""
    delays = iter(RETRY_DELAYS)
    while True:
        try:
            return await call()
        except DISCORD_ERRORS as exc:
            delay = next(delays, None)
            # discord.py has already retried the other 5xx errors for a while.
            retry = not isinstance(exc, discord.HTTPException) or exc.status == 503
            if not retry or delay is None:
                raise
            log.info("%s failed (%s), retrying in %ss", what, describe(exc), delay)
            await asyncio.sleep(delay)


async def send(target: discord.abc.Messageable, **kwargs: Any) -> discord.Message:
    """target.send() with retries. Every try uses the same nonce: if a "failed"
    try did go through, Discord hands back that message instead of posting (and
    pinging) a second time."""
    nonce = secrets.token_hex(12)
    return await with_retry(lambda: target.send(nonce=nonce, **kwargs), "Discord post")
