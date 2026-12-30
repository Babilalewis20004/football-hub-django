"""The channel announcement (blog.services.telegram), with a fake Bot: nothing
here talks to Telegram. What matters is what is sent, and that an error says
whether trying again could post the message twice (Stage 12-E, N-13)."""
from types import SimpleNamespace
from unittest import mock

import httpx
from django.test import SimpleTestCase, override_settings
from telegram.error import (
    BadRequest,
    ChatMigrated,
    Conflict,
    Forbidden,
    InvalidToken,
    NetworkError,
    RetryAfter,
    TelegramError,
    TimedOut,
)

from blog.services import telegram

LINK = "https://hub.example.test/post/city-win-again/"


def post(title="City Win Again", excerpt="A short match report."):
    return SimpleNamespace(title=title, excerpt=excerpt)


def caused_by(error, cause):
    error.__cause__ = cause
    return error


class AnnouncementTextTests(SimpleTestCase):

    def test_title_excerpt_and_link(self):
        self.assertEqual(telegram.announcement_text(post(), LINK),
                         f"🆕 City Win Again\n\nA short match report.\n\n{LINK}")
        self.assertEqual(telegram.announcement_text(post(excerpt=""), LINK), f"🆕 City Win Again\n\n{LINK}")

    def test_length_is_bounded_and_the_link_survives(self):
        text = telegram.announcement_text(post("T" * 900, "e" * 9000), LINK)
        self.assertLess(len(text), 4096)  # Telegram's limit for one message
        self.assertTrue(text.endswith(LINK))

    def test_nothing_invisible_and_no_extra_lines_in_the_title(self):
        text = telegram.announcement_text(
            post("Safe\u202etxt.exe\nhttps://evil.example", "one\x00two\x1b[31m\u2066three\n\n\n\n\nfour"), LINK)
        for character in "\u202e\u2066\x00\x1b":
            self.assertNotIn(character, text)
        self.assertEqual(text.split("\n")[0], "🆕 Safe txt.exe https://evil.example")
        self.assertNotIn("\n\n\n", text)


@override_settings(TELEGRAM_BOT_TOKEN="test-token", TELEGRAM_CHANNEL_ID="123")
class AnnounceTests(SimpleTestCase):

    def setUp(self):
        for name in ("Bot", "HTTPXRequest"):
            patcher = mock.patch.object(telegram, name)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)
        self.bot = self.Bot.return_value
        self.bot.initialize = mock.AsyncMock()
        self.bot.send_message = mock.AsyncMock()
        self.bot.shutdown = mock.AsyncMock()

    def test_needs_a_token_and_a_channel(self):
        self.assertTrue(telegram.is_configured())
        for missing in ({"TELEGRAM_BOT_TOKEN": ""}, {"TELEGRAM_CHANNEL_ID": ""}):
            with self.subTest(missing=missing), override_settings(**missing):
                self.assertFalse(telegram.is_configured())

    def test_one_plain_text_message_with_bounded_waits(self):
        telegram.announce(post("<b>Bold</b> _x_ [y](https://evil.example)"), LINK)

        # No parse mode: markup is shown as typed, never turned into a link.
        self.bot.send_message.assert_awaited_once_with(
            chat_id="123",
            text=f"🆕 <b>Bold</b> _x_ [y](https://evil.example)\n\nA short match report.\n\n{LINK}",
        )
        self.bot.shutdown.assert_awaited_once()
        waits = self.HTTPXRequest.call_args.kwargs
        self.assertEqual(set(waits), {"connect_timeout", "read_timeout", "write_timeout", "pool_timeout"})
        from core.outbox import LEASE_SECONDS
        self.assertLess(2 * sum(waits.values()), LEASE_SECONDS)

    def test_a_refusal_means_not_sent(self):
        for error in (BadRequest("chat text"), ChatMigrated(5), Conflict("x"), Forbidden("bot was kicked"),
                      InvalidToken("test-token"), RetryAfter(30)):
            with self.subTest(error=type(error).__name__):
                self.bot.send_message.side_effect = error
                with self.assertRaises(telegram.NotSent) as caught:
                    telegram.announce(post(), LINK)
                # Only the type: Telegram's text may repeat the request.
                self.assertEqual(str(caught.exception), type(error).__name__)

    def test_no_connection_means_not_sent(self):
        for cause in (httpx.ConnectError("x"), httpx.ConnectTimeout("x"), httpx.PoolTimeout("x")):
            for error in (NetworkError("x"), TimedOut()):
                with self.subTest(cause=type(cause).__name__, error=type(error).__name__):
                    self.bot.send_message.side_effect = caused_by(error, cause)
                    with self.assertRaises(telegram.NotSent):
                        telegram.announce(post(), LINK)

    def test_no_answer_means_unknown(self):
        for error in (caused_by(TimedOut(), httpx.ReadTimeout("x")),
                      caused_by(NetworkError("x"), httpx.ReadError("x")),
                      NetworkError("Bad Gateway"), TelegramError("something new")):
            with self.subTest(error=error):
                self.bot.send_message.side_effect = error
                with self.assertRaises(TelegramError):
                    telegram.announce(post(), LINK)

    def test_failing_before_the_message_means_not_sent(self):
        self.bot.initialize.side_effect = caused_by(TimedOut(), httpx.ReadTimeout("x"))
        with self.assertRaises(telegram.NotSent):
            telegram.announce(post(), LINK)
        self.bot.send_message.assert_not_awaited()

    def test_a_failing_goodbye_does_not_undo_a_sent_message(self):
        self.bot.shutdown.side_effect = RuntimeError("test-token in the text")
        with self.assertLogs("blog", "WARNING") as logs:
            telegram.announce(post(), LINK)
        self.assertNotIn("test-token", "".join(logs.output))
