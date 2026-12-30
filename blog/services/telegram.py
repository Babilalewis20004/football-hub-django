"""The "new article" announcement in the configured Telegram channel.

Only the outbox handler in blog.workflow calls this, in the worker, which is
the only service that holds the bot token. A channel post cannot be taken
back quietly, so the caller must know whether trying again could post it
twice: announce() raises NotSent when it certainly could not have arrived,
and anything else when that is not certain.
"""
import asyncio
import logging
import re

import httpx
from django.conf import settings
from telegram import Bot
from telegram.error import (
    BadRequest,
    ChatMigrated,
    Conflict,
    Forbidden,
    InvalidToken,
    RetryAfter,
    TelegramError,
)
from telegram.request import HTTPXRequest

logger = logging.getLogger("blog")

# Bounded network waits (TM-09): a slow Telegram API must not hold an outbox
# delivery (and a worker slot) indefinitely. Two requests with all of these
# stay below core.outbox.LEASE_SECONDS.
CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 10.0
WRITE_TIMEOUT = 10.0
POOL_TIMEOUT = 5.0
TITLE_MAX_CHARS = 200
TEXT_MAX_CHARS = 1000

# Telegram answered, and refused the message.
_REFUSED = (BadRequest, ChatMigrated, Conflict, Forbidden, InvalidToken, RetryAfter)
# No request reached Telegram.
_NEVER_LEFT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)

# Control characters, and those that change the direction of the text.
_INVISIBLE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]")


class NotSent(Exception):
    """The message is certainly not in the channel."""


def _plain(text, limit):
    text = _INVISIBLE.sub(" ", (text or "").replace("\r\n", "\n"))
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:limit]


def announcement_text(post, absolute_url):
    """Plain text: sent without a parse mode, so markup in a title or an
    excerpt is shown as typed."""
    title = _plain(post.title, TITLE_MAX_CHARS).replace("\n", " ")
    return "\n\n".join(part for part in (f"🆕 {title}", _plain(post.excerpt, TEXT_MAX_CHARS), absolute_url) if part)


def is_configured():
    return bool(settings.TELEGRAM_BOT_TOKEN and settings.TELEGRAM_CHANNEL_ID)


def announce(post, absolute_url):
    """Send the announcement once. Raises NotSent, or whatever left it open
    whether the message arrived."""
    asyncio.run(_send_message(
        settings.TELEGRAM_BOT_TOKEN, settings.TELEGRAM_CHANNEL_ID, announcement_text(post, absolute_url),
    ))


async def _send_message(token, channel_id, text):
    bot = Bot(token=token, request=HTTPXRequest(
        connect_timeout=CONNECT_TIMEOUT, read_timeout=READ_TIMEOUT,
        write_timeout=WRITE_TIMEOUT, pool_timeout=POOL_TIMEOUT,
    ))
    asked = False
    try:
        await bot.initialize()  # asks who the bot is; the message comes after
        asked = True
        await bot.send_message(chat_id=channel_id, text=text)
    except TelegramError as exc:
        if not asked or isinstance(exc, _REFUSED) or isinstance(exc.__cause__, _NEVER_LEFT):
            # The type only: Telegram's error text can echo the request.
            raise NotSent(type(exc).__name__) from exc
        raise
    finally:
        try:
            await bot.shutdown()
        except Exception as exc:  # noqa: BLE001 - says nothing about the message
            logger.warning("Closing the Telegram connection failed (%s)", type(exc).__name__)
