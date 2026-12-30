import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings

from assistant import guardrails
from assistant.agent import agent
from assistant.guardrails import GuardrailError
from assistant.memory import build_history
from assistant.models import Conversation, Message, UsageEvent
from assistant.streaming import prepare_turn, stream_turn
from assistant.summaries import summarize_conversation

from .agent_helpers import ENABLED, parse_sse, reset_cache, stalling_model, summary_model

User = get_user_model()


class CleanInputTests(SimpleTestCase):
    def test_normalises_and_strips_invisible_characters(self):
        raw = '\uff28aaland\u200b scored\u202e\x00 twice\n\n\n\nok'

        self.assertEqual(guardrails.clean_input(raw), 'Haaland scored twice\n\nok')

    def test_rejects_non_text_empty_and_too_long(self):
        for raw, code in ((None, 'invalid_message'), (' \u200b ', 'empty_message'), ('x' * 2001, 'message_too_long')):
            with self.subTest(code=code), self.assertRaises(GuardrailError) as ctx:
                guardrails.clean_input(raw)
            self.assertEqual(ctx.exception.code, code)

    def test_far_too_long_a_text_is_not_even_normalised(self):
        # One character can become eighteen: 2.5 MB of them took 1 GB (V-26).
        with mock.patch('assistant.guardrails.unicodedata.normalize', side_effect=AssertionError):
            with self.assertRaises(GuardrailError) as ctx:
                guardrails.clean_input('\ufdfa' * 8001)
        self.assertEqual(ctx.exception.code, 'message_too_long')
        # Longer than the limit only because its accents are typed separately.
        self.assertEqual(guardrails.clean_input('e\u0301' * 1500), '\u00e9' * 1500)


class OutputSanitizerTests(SimpleTestCase):
    def test_link_rules(self):
        allowed = ['/post/derby/', '/saved/']
        blocked = ['//evil.example/x', '/\\evil.example', 'javascript:alert(1)', 'http://evil.example', 'https://evil.example']
        for href in allowed:
            self.assertTrue(guardrails._href_allowed(href), href)
        for href in blocked:
            self.assertFalse(guardrails._href_allowed(href), href)

    @override_settings(ASSISTANT_LINK_ALLOWED_HOSTS=['www.uefa.com'])
    def test_no_spelling_of_a_link_gets_past_the_list_of_hosts(self):
        for address in (
            'https://www.uefa.com\u2100@evil.example/',  # urlsplit() raises an error, and nh3 then kept the link
            'https://user\uff0fx@evil.example/',
            'https://evil.example\\@www.uefa.com/',  # a browser opens evil.example
            'https://evil.example@www.uefa.com/',
            '/&#9;/evil.example/', '/\\evil.example/', 'https://[www.uefa.com/',
        ):
            for sources in (None, {}):
                with self.subTest(address=ascii(address), sources=sources):
                    html = guardrails.render_answer_html(f'[x](<{address}>)', sources)
                    self.assertNotIn('href', html)
        # A page of this site that no tool returned.
        self.assertNotIn('href', guardrails.render_answer_html('[x](<\\post/other/>)', {'/post/derby/': None}))
        self.assertIn('href="https://www.uefa.com/news/"',
                      guardrails.render_answer_html('[x](https://www.uefa.com/news/)', {}))

    @override_settings(ASSISTANT_LINK_ALLOWED_HOSTS=['www.uefa.com'])
    def test_allowlisted_https_host(self):
        self.assertTrue(guardrails._href_allowed('https://www.uefa.com/news/'))
        self.assertFalse(guardrails._href_allowed('http://www.uefa.com/news/'))

    def test_a_short_reply_cannot_become_a_huge_page(self):
        # Formatting left open is repeated in every later paragraph, without
        # end if each tag has another attribute (V-26).
        reply = '<p>' + ''.join(f'<strong x={n}>' for n in range(150)) + '<p>x' * 150
        self.assertLess(guardrails.render_answer_html(reply).count('<strong>'), 700)

    def test_markdown_renders_to_safe_subset(self):
        html = guardrails.render_answer_html('- **a**\n- `b`\n\n<div onclick="x">c</div>')

        self.assertEqual(html, '<ul>\n<li><strong>a</strong></li>\n<li><code>b</code></li>\n</ul>\nc')


class CostTests(SimpleTestCase):
    @override_settings(ASSISTANT_INPUT_PRICE_PER_MTOK=3.0, ASSISTANT_OUTPUT_PRICE_PER_MTOK=15.0)
    def test_configured_prices(self):
        self.assertEqual(guardrails.turn_cost(1_000_000, 100_000), Decimal('4.5'))

    @override_settings(ASSISTANT_INPUT_PRICE_PER_MTOK=0.0, ASSISTANT_OUTPUT_PRICE_PER_MTOK=0.0)
    def test_unknown_model_costs_zero_and_warns_once(self):
        def boom():
            raise LookupError('no price')
        response = SimpleNamespace(cost=boom, model_name='mystery-model')
        guardrails._warned_unpriced.discard('mystery-model')

        with self.assertLogs('assistant', level='WARNING') as logs:
            self.assertEqual(guardrails.turn_cost(10, 10, [response, response]), Decimal('0'))
        self.assertEqual(len(logs.output), 1)


class RateLimitTests(TestCase):
    def setUp(self):
        reset_cache()

    @override_settings(ASSISTANT_RATE_LIMIT_PER_MINUTE=2, ASSISTANT_RATE_LIMIT_PER_DAY=100)
    def test_minute_window_and_retry_after(self):
        now = 1_000_000_040.0  # 20s into a minute (1_000_000_020 is a multiple of 60)
        guardrails.enforce_rate_limit(1, now)
        guardrails.enforce_rate_limit(1, now)

        with self.assertRaises(GuardrailError) as ctx:
            guardrails.enforce_rate_limit(1, now)
        self.assertEqual((ctx.exception.status, ctx.exception.retry_after), (429, 40))
        guardrails.enforce_rate_limit(1, now + 60)  # next window
        guardrails.enforce_rate_limit(2, now)  # other user unaffected


class AccessRuleTests(TestCase):
    def test_matrix(self):
        reader = User.objects.create_user('r', 'r@test.com', 'Password123!')
        editor = User.objects.create_user('e', 'e@test.com', 'Password123!', role='editor')
        staff = User.objects.create_user('s', 's@test.com', 'Password123!', is_staff=True)

        with override_settings(ASSISTANT_ENABLED=False):
            self.assertFalse(guardrails.can_use_assistant(staff))
        with override_settings(ASSISTANT_ENABLED=True, ASSISTANT_STAFF_ONLY=True):
            self.assertEqual(
                [guardrails.can_use_assistant(u) for u in (reader, editor, staff)], [False, True, True],
            )
        with override_settings(ASSISTANT_ENABLED=True, ASSISTANT_STAFF_ONLY=False):
            self.assertTrue(guardrails.can_use_assistant(reader))


# Consolidated brief H (TM-17): a summary is now admitted through the usage
# ledger, which refuses a model with no known price. These tests use an
# offline model, so they configure a price (as agent_helpers.ENABLED does).
@override_settings(ASSISTANT_MODEL='test', ASSISTANT_FALLBACK_MODEL='',
                   ASSISTANT_INPUT_PRICE_PER_MTOK=1.0, ASSISTANT_OUTPUT_PRICE_PER_MTOK=2.0)
class MemoryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('m', 'm@test.com', 'Password123!')
        self.conversation = Conversation.objects.create(user=self.user)

    def add_turn(self, question, answer, status=Message.STATUS_COMPLETE):
        Message.objects.create(conversation=self.conversation, role='user', content=question)
        return Message.objects.create(conversation=self.conversation, role='assistant', content=answer, status=status)

    def test_window_keeps_newest_complete_turns(self):
        self.add_turn('q1 ' + 'x' * 400, 'a1')
        self.add_turn('q2', 'partial', status=Message.STATUS_CANCELLED)
        self.add_turn('q3', 'a3')

        history = build_history(self.conversation, budget=50)

        texts = [part.content for message in history.messages for part in message.parts]
        self.assertEqual(texts, ['q3', 'a3'])  # q1 doesn't fit, q2 never completed
        self.assertTrue(history.needs_summary)

    def test_summary_folds_old_turns_and_history_skips_them(self):
        self.add_turn('Who is Arsenal captain?', 'Martin Odegaard.')
        last_old = self.add_turn('And their manager?', 'Mikel Arteta.')
        self.add_turn('q-new', 'a-new')

        # A tiny window: only the newest turn fits, the two older ones fold.
        outcome = summarize_conversation(
            self.conversation.id, model=summary_model('Reader asked about Arsenal.'), budget=5,
        )

        self.conversation.refresh_from_db()
        self.assertEqual(outcome, 'summarized')
        self.assertEqual(self.conversation.summary, 'Reader asked about Arsenal.')
        self.assertEqual(self.conversation.summarized_through_id, last_old.id)
        history = build_history(self.conversation)
        texts = [part.content for message in history.messages for part in message.parts]
        self.assertEqual(texts, ['q-new', 'a-new'])
        self.assertEqual(history.summary, 'Reader asked about Arsenal.')

        # The summary was paid for, so it counts towards the budgets.
        event = UsageEvent.objects.get()
        self.assertEqual((event.user_id, event.kind), (self.user.id, UsageEvent.KIND_SUMMARY))
        self.assertGreater(event.input_tokens + event.output_tokens, 0)
        self.assertEqual(guardrails.tokens_used_today(self.user.id), event.input_tokens + event.output_tokens)


class UsageLedgerTests(TestCase):
    def setUp(self):
        reset_cache()
        self.user = User.objects.create_user('u', 'u@test.com', 'Password123!')

    def test_nothing_recorded_for_a_call_that_used_nothing(self):
        guardrails.record_usage(self.user.id, UsageEvent.KIND_TURN, input_tokens=0, output_tokens=0, cost_usd=0)
        self.assertFalse(UsageEvent.objects.exists())

    def test_spend_survives_account_deletion(self):
        guardrails.record_usage(
            self.user.id, UsageEvent.KIND_TURN, input_tokens=10, output_tokens=5, cost_usd=Decimal('0.5'),
        )
        self.user.delete()

        self.assertIsNone(UsageEvent.objects.get().user_id)
        self.assertEqual(guardrails.monthly_spend(), Decimal('0.5'))

    def test_migration_backfills_the_ledger_from_existing_replies(self):
        from importlib import import_module

        from django.apps import apps

        backfill = import_module('assistant.migrations.0003_usageevent').backfill_from_messages
        conversation = Conversation.objects.create(user=self.user)
        Message.objects.create(conversation=conversation, role='user', content='q')
        Message.objects.create(conversation=conversation, role='assistant', status='error')  # used nothing
        reply = Message.objects.create(
            conversation=conversation, role='assistant', model='m', input_tokens=7, output_tokens=3,
            cost_usd=Decimal('0.25'),
        )

        backfill(apps, None)

        event = UsageEvent.objects.get()
        self.assertEqual(
            (event.user_id, event.kind, event.model, event.input_tokens, event.output_tokens,
             event.cost_usd, event.created_at),
            (self.user.id, 'turn', 'm', 7, 3, Decimal('0.25'), reply.created_at),
        )


@ENABLED
class CancellationTests(TestCase):
    """Stop / disconnect: Django closes the stream with aclose()."""

    def setUp(self):
        reset_cache()
        self.user = User.objects.create_user('c', 'c@test.com', 'Password123!')
        self.conversation = Conversation.objects.create(user=self.user)

    async def test_closing_the_stream_keeps_partial_text_and_frees_the_lock(self):
        from asgiref.sync import sync_to_async

        await guardrails.aacquire_stream_lock(self.user.id)  # as the view does
        turn = await sync_to_async(prepare_turn)(self.conversation, self.user.id, 'Tell me about Pele')
        stream = stream_turn(turn)

        with agent.override(model=stalling_model('Pele won three ')):
            received = []
            async for chunk in stream:
                received.extend(parse_sse(chunk))
                if received[-1][0] == 'delta':
                    break
            await asyncio.wait_for(stream.aclose(), timeout=5)

        reply = await Message.objects.aget(pk=turn.assistant_message_id)
        self.assertEqual(reply.status, Message.STATUS_CANCELLED)
        self.assertEqual(reply.content, 'Pele won three ')
        self.assertGreater(reply.output_tokens, 0)
        self.assertTrue(await guardrails.aacquire_stream_lock(self.user.id))
        # The estimate is billed to the ledger too.
        event = await UsageEvent.objects.aget()
        self.assertEqual((event.input_tokens, event.output_tokens), (reply.input_tokens, reply.output_tokens))
