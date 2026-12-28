import asyncio
import logging

from django.conf import settings
from telegram import Bot
from telegram.error import TelegramError
from telegram.request import HTTPXRequest

logger = logging.getLogger("blog")

# Bounded network waits (TM-09): a slow Telegram API must not hold an outbox
# delivery (and a worker slot) indefinitely.
CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 10.0
WRITE_TIMEOUT = 10.0
POOL_TIMEOUT = 5.0
TEXT_MAX_CHARS = 1000


class TelegramNotConfigured(Exception):
    pass


def _announcement_text(post, absolute_url):
    excerpt = (post.excerpt or "")[:TEXT_MAX_CHARS]
    return f"🆕 {post.title[:200]}\n\n{excerpt}\n\n{absolute_url}"


def announce_or_raise(post, absolute_url):
    """Send the announcement; raise TelegramNotConfigured when disabled and
    let TelegramError/network errors propagate, so the outbox retries."""
    token = settings.TELEGRAM_BOT_TOKEN
    channel_id = settings.TELEGRAM_CHANNEL_ID
    if not token or not channel_id:
        raise TelegramNotConfigured()
    asyncio.run(_send_message(token, channel_id, _announcement_text(post, absolute_url)))


def send_new_post_announcement(post, absolute_url):
    """Post a "new article" announcement to the configured Telegram channel.

    Best-effort: disabled when no token/channel is configured, and any
    Telegram-side failure is logged rather than raised. Returns True only
    when the message actually sent. Publishing no longer calls this inline:
    blog.workflow queues the announcement through the outbox, whose handler
    uses announce_or_raise so failures are retried.
    """
    try:
        announce_or_raise(post, absolute_url)
        return True
    except TelegramNotConfigured:
        return False
    except TelegramError as exc:
        # The exception type only: Telegram error text can echo the request.
        logger.error("Failed to send Telegram announcement for post %s (%s)",
                     getattr(post, "pk", None), type(exc).__name__)
        return False


async def _send_message(token, channel_id, text):
    request = HTTPXRequest(
        connect_timeout=CONNECT_TIMEOUT, read_timeout=READ_TIMEOUT,
        write_timeout=WRITE_TIMEOUT, pool_timeout=POOL_TIMEOUT,
    )
    async with Bot(token=token, request=request) as bot:
        await bot.send_message(chat_id=channel_id, text=text)
