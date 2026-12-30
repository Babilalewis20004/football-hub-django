"""Consolidated brief H/G/I: usage ledger, admission control, offer-only
handoff, link provenance, outbound redaction and RAG revision integrity.

Offline only: FunctionModel / TestEmbeddingModel fakes, no provider calls.
"""
import asyncio
import json
import threading
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection, connections
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from pydantic_ai.embeddings import TestEmbeddingModel

from assistant import guardrails, ledger
from assistant.agent import agent
from assistant.embeddings import EmbeddingRefused, PostEmbedder
from assistant.indexing import index_post, stale_index_post_ids
from assistant.models import Conversation, Message, PostChunk, UsageEvent, UsageReservation
from assistant.retrieval import hybrid_search
from assistant.streaming import prepare_turn, stream_turn

from .agent_helpers import ENABLED, failing_model, parse_sse, read_stream, reset_cache, stalling_model, text_model
from .helpers import FakeEmbedder, make_author, make_category, make_post, words

User = get_user_model()

PRICED = override_settings(
    ASSISTANT_MODEL='test', ASSISTANT_FALLBACK_MODEL='',
    ASSISTANT_INPUT_PRICE_PER_MTOK=1.0, ASSISTANT_OUTPUT_PRICE_PER_MTOK=2.0,
    ASSISTANT_MONTHLY_BUDGET_USD=1000.0, ASSISTANT_DAILY_TOKEN_BUDGET=1_000_000,
    ASSISTANT_TURN_TOKEN_LIMIT=20_000, ASSISTANT_MAX_CONCURRENT_TURNS=20,
    ASSISTANT_RESERVATION_TTL_SECONDS=300, ASSISTANT_ALLOW_ZERO_PRICE=False,
)


def admit_turn(user_id=None, **kwargs):
    defaults = dict(user_id=user_id, kind=UsageEvent.KIND_TURN, models=['test'], reserve_tokens=20_000)
    defaults.update(kwargs)
    return ledger.admit(**defaults)


class RatesTests(SimpleTestCase):
    def setUp(self):
        ledger._table_rates.cache_clear()

    @PRICED
    def test_configured_prices_win(self):
        rates = ledger.rates_for('openai:gpt-4o')
        self.assertEqual(rates.cost(1_000_000, 1_000_000), Decimal('3'))

    @override_settings(ASSISTANT_INPUT_PRICE_PER_MTOK=0.0, ASSISTANT_OUTPUT_PRICE_PER_MTOK=0.0)
    def test_price_table_is_used_for_a_known_model(self):
        rates = ledger.rates_for('openai:gpt-4o')
        self.assertGreater(rates.input, 0)
        self.assertGreater(rates.output, 0)

    @override_settings(ASSISTANT_INPUT_PRICE_PER_MTOK=0.0, ASSISTANT_OUTPUT_PRICE_PER_MTOK=0.0,
                       ASSISTANT_ALLOW_ZERO_PRICE=False)
    def test_unknown_model_is_refused(self):
        for ref in ('openai:no-such-model-xyz', 'test', 'function:anything', ''):
            with self.subTest(ref=ref), self.assertRaises(ledger.Unpriced):
                ledger.rates_for(ref)
        with self.assertRaises(ledger.Unpriced):
            ledger.worst_rates([])

    @override_settings(ASSISTANT_INPUT_PRICE_PER_MTOK=0.0, ASSISTANT_OUTPUT_PRICE_PER_MTOK=0.0,
                       ASSISTANT_ALLOW_ZERO_PRICE=True)
    def test_zero_price_only_by_explicit_opt_in(self):
        self.assertEqual(ledger.rates_for('test').worst, 0)

    @override_settings(ASSISTANT_EMBEDDING_PRICE_PER_MTOK=0.1)
    def test_embedding_price(self):
        rates = ledger.rates_for('test', UsageEvent.KIND_EMBEDDING)
        self.assertEqual(rates.cost(1_000_000, 0), Decimal('0.1'))

    def test_provider_aliases(self):
        self.assertEqual(ledger.split_model_ref('google-gla:gemini-x'), ('google', 'gemini-x'))
        self.assertEqual(ledger.split_model_ref('plain'), (None, 'plain'))

    @override_settings(ASSISTANT_INPUT_PRICE_PER_MTOK=0.0, ASSISTANT_OUTPUT_PRICE_PER_MTOK=0.0)
    def test_unpriced_response_is_charged_at_admitted_rates(self):
        class Response:
            model_name = 'mystery'
            usage = mock.Mock(input_tokens=1000, output_tokens=1000)

            def cost(self):
                raise LookupError('no price')

        rates = ledger.Rates(Decimal('0.001'), Decimal('0.002'))
        self.assertEqual(guardrails.turn_cost(1000, 1000, [Response()], rates), Decimal('3'))


@PRICED
class AdmissionTests(TestCase):
    def setUp(self):
        reset_cache()
        self.user = User.objects.create_user('ledger-u', 'lu@test.com', 'Password123!')

    def test_reserves_worst_case_and_settles_once(self):
        reservation = admit_turn(self.user.id)
        # 20,000 tokens at the dearer ($2/Mtok) rate.
        self.assertEqual(reservation.reserved_usd, Decimal('0.040000'))
        self.assertEqual(ledger.reserved_month_cost(), Decimal('0.04'))

        event = ledger.settle(reservation.pk, input_tokens=100, output_tokens=50, cost_usd=Decimal('0.0002'))
        again = ledger.settle(reservation.pk, input_tokens=999, output_tokens=999, cost_usd=Decimal('9'))

        self.assertIsNotNone(event)
        self.assertIsNone(again)
        self.assertEqual(UsageEvent.objects.get().reservation_id, reservation.pk)
        self.assertEqual(ledger.reserved_month_cost(), 0)
        reservation.refresh_from_db()
        self.assertEqual(reservation.state, UsageReservation.STATE_SETTLED)

    def test_zero_usage_settles_without_a_ledger_row(self):
        reservation = admit_turn(self.user.id)
        self.assertIsNone(ledger.settle(reservation.pk, input_tokens=0, output_tokens=0, cost_usd=0))
        self.assertFalse(UsageEvent.objects.exists())
        self.assertEqual(ledger.reserved_month_cost(), 0)

    @override_settings(ASSISTANT_MONTHLY_BUDGET_USD=0.1)
    def test_monthly_cap_counts_reservations_in_flight(self):
        admit_turn(self.user.id)
        admit_turn(self.user.id)  # 0.08 reserved
        with self.assertRaises(ledger.AdmissionRefused) as ctx:
            admit_turn(self.user.id)  # would be 0.12
        self.assertEqual(ctx.exception.code, 'unavailable')

    @override_settings(ASSISTANT_DAILY_TOKEN_BUDGET=40_000)
    def test_daily_allowance_counts_reservations_in_flight(self):
        admit_turn(self.user.id, daily_headroom=800)
        admit_turn(self.user.id, daily_headroom=800)  # 20,000 in flight + 800 <= 40,000
        with self.assertRaises(ledger.AdmissionRefused) as ctx:
            admit_turn(self.user.id, daily_headroom=800)  # 40,000 in flight + 800 > 40,000
        self.assertEqual(ctx.exception.code, 'daily_budget')
        # Someone else's allowance is untouched.
        other = User.objects.create_user('ledger-o', 'lo@test.com', 'Password123!')
        admit_turn(other.id, daily_headroom=800)

    @override_settings(ASSISTANT_MAX_CONCURRENT_TURNS=2)
    def test_concurrency_limit(self):
        admit_turn(self.user.id, concurrency=True)
        admit_turn(None, concurrency=True)
        with self.assertRaises(ledger.AdmissionRefused) as ctx:
            admit_turn(self.user.id, concurrency=True)
        self.assertEqual(ctx.exception.code, 'busy')

    @override_settings(ASSISTANT_INPUT_PRICE_PER_MTOK=0.0, ASSISTANT_OUTPUT_PRICE_PER_MTOK=0.0)
    def test_unpriced_model_is_refused_before_reserving(self):
        with self.assertRaises(ledger.Unpriced):
            admit_turn(self.user.id)
        self.assertFalse(UsageReservation.objects.exists())

    def test_expired_reservation_is_charged_in_full_exactly_once(self):
        reservation = admit_turn(self.user.id)
        UsageReservation.objects.filter(pk=reservation.pk).update(expires_at=timezone.now() - timedelta(seconds=1))

        self.assertEqual(ledger.reconcile_expired(), 1)
        self.assertEqual(ledger.reconcile_expired(), 0)
        # A late settle within what was charged adds nothing.
        self.assertIsNone(ledger.settle(reservation.pk, input_tokens=5, output_tokens=5, cost_usd=Decimal('0.01')))

        event = UsageEvent.objects.get()
        self.assertEqual(
            (event.outcome, event.estimated, event.cost_usd, event.input_tokens),
            (UsageEvent.OUTCOME_EXPIRED, True, reservation.reserved_usd, reservation.reserved_tokens),
        )

    def test_admission_settles_expired_reservations_first(self):
        stale = admit_turn(self.user.id)
        UsageReservation.objects.filter(pk=stale.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        admit_turn(self.user.id)
        stale.refresh_from_db()
        self.assertEqual(stale.state, UsageReservation.STATE_EXPIRED)

    def test_reconcile_command(self):
        stale = admit_turn(self.user.id)
        UsageReservation.objects.filter(pk=stale.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        out = StringIO()
        call_command('assistant_reconcile', stdout=out)
        self.assertIn('expired_reservations=1 settled=0', out.getvalue())
        call_command('assistant_reconcile', '--apply', stdout=out)
        self.assertIn('settled=1', out.getvalue())
        self.assertEqual(UsageEvent.objects.filter(outcome=UsageEvent.OUTCOME_EXPIRED).count(), 1)

    def test_account_deletion_never_lowers_totals(self):
        reservation = admit_turn(self.user.id)
        ledger.settle(reservation.pk, input_tokens=10, output_tokens=10, cost_usd=Decimal('0.5'))
        before = ledger.settled_month_cost()
        self.user.delete()
        self.assertEqual(ledger.settled_month_cost(), before)


class AdmissionConcurrencyTests(TransactionTestCase):
    """Real PostgreSQL connections racing for the last of the budget."""

    @PRICED
    @override_settings(ASSISTANT_MONTHLY_BUDGET_USD=0.2)  # room for 5 x $0.04
    def test_parallel_admissions_never_exceed_the_cap(self):
        if connection.vendor != 'postgresql':
            self.skipTest('advisory locks need PostgreSQL')
        results, barrier = [], threading.Barrier(12)

        def worker():
            try:
                barrier.wait(timeout=10)
                admit_turn(None)
                results.append('ok')
            except ledger.AdmissionRefused as exc:
                results.append(exc.code)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=worker) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertEqual(results.count('ok'), 5)
        self.assertEqual(results.count('unavailable'), 7)
        self.assertLessEqual(ledger.reserved_month_cost(), Decimal('0.2'))


@ENABLED
@override_settings(ASSISTANT_MAX_CONCURRENT_TURNS=20, ASSISTANT_RESERVATION_TTL_SECONDS=300,
                   ASSISTANT_ALLOW_ZERO_PRICE=False, ASSISTANT_TURN_TOKEN_LIMIT=20_000)
class TurnLedgerTests(TestCase):
    def setUp(self):
        reset_cache()
        self.reader = User.objects.create_user('turn-r', 'tr@test.com', 'Password123!')

    async def ask(self, conversation, text):
        return await self.async_client.post(
            reverse('assistant:messages', args=[conversation.id]),
            data=json.dumps({'message': text}), content_type='application/json',
        )

    async def test_completed_turn_settles_its_reservation(self):
        conversation = await Conversation.objects.acreate(user=self.reader)
        await self.async_client.aforce_login(self.reader)
        with agent.override(model=text_model('Hello')):
            await read_stream(await self.ask(conversation, 'hi'))

        event = await UsageEvent.objects.aget()
        reservation = await UsageReservation.objects.aget()
        self.assertEqual((event.reservation_id, event.outcome, event.estimated),
                         (reservation.pk, UsageEvent.OUTCOME_COMPLETE, False))
        self.assertEqual(reservation.state, UsageReservation.STATE_SETTLED)

    async def test_failed_turn_releases_its_reservation(self):
        conversation = await Conversation.objects.acreate(user=self.reader)
        await self.async_client.aforce_login(self.reader)
        with agent.override(model=failing_model()):
            events = await read_stream(await self.ask(conversation, 'hi'))

        self.assertEqual(events[-1][0], 'error')
        # An unknown failure may have been billed: charged, as an estimate.
        event = await UsageEvent.objects.aget()
        self.assertEqual((event.outcome, event.estimated), (UsageEvent.OUTCOME_ERROR, True))
        self.assertGreater(event.cost_usd, 0)
        self.assertFalse(await UsageReservation.objects.filter(state=UsageReservation.STATE_ACTIVE).aexists())

    @override_settings(ASSISTANT_INPUT_PRICE_PER_MTOK=0.0, ASSISTANT_OUTPUT_PRICE_PER_MTOK=0.0)
    async def test_unpriced_model_is_refused_with_nothing_saved(self):
        conversation = await Conversation.objects.acreate(user=self.reader)
        await self.async_client.aforce_login(self.reader)

        response = await self.ask(conversation, 'hi')

        self.assertEqual((response.status_code, json.loads(response.content)['error']), (503, 'unavailable'))
        self.assertFalse(await Message.objects.filter(conversation=conversation).aexists())
        self.assertTrue(await guardrails.aacquire_stream_lock(self.reader.id))  # lock released

    @override_settings(ASSISTANT_MAX_CONCURRENT_TURNS=1)
    async def test_site_concurrency_limit_returns_busy(self):
        await sync_to_async(admit_turn)(None, concurrency=True)
        conversation = await Conversation.objects.acreate(user=self.reader)
        await self.async_client.aforce_login(self.reader)

        response = await self.ask(conversation, 'hi')

        self.assertEqual((response.status_code, json.loads(response.content)['error']), (429, 'busy'))
        self.assertTrue(await guardrails.aacquire_stream_lock(self.reader.id))

    async def test_cancelled_turn_is_charged_an_estimate(self):
        conversation = await Conversation.objects.acreate(user=self.reader)
        await guardrails.aacquire_stream_lock(self.reader.id)
        reservation = await sync_to_async(admit_turn)(self.reader.id)
        turn = await sync_to_async(prepare_turn)(conversation, self.reader.id, 'Tell me about Pele', reservation.pk)
        stream = stream_turn(turn)
        with agent.override(model=stalling_model('Pele won three ')):
            received = []
            async for chunk in stream:
                received.extend(parse_sse(chunk))
                if received[-1][0] == 'delta':
                    break
            await asyncio.wait_for(stream.aclose(), timeout=5)

        event = await UsageEvent.objects.aget()
        self.assertEqual((event.outcome, event.estimated, event.reservation_id),
                         (UsageEvent.OUTCOME_CANCELLED, True, reservation.pk))
        self.assertGreater(event.cost_usd, 0)


@override_settings(ASSISTANT_REDACT_PII=True, ASSISTANT_LINK_ALLOWED_HOSTS=['www.uefa.com'])
class OutputProvenanceAndRedactionTests(SimpleTestCase):
    SOURCES = {'/post/derby/': {'url': '/post/derby/'}}

    def test_site_links_only_to_retrieved_sources(self):
        html = guardrails.render_answer_html('[a](/post/derby/) [b](/accounts/delete/) [c](/post/other/)', self.SOURCES)
        self.assertIn('href="/post/derby/"', html)
        self.assertNotIn('/accounts/delete/', html)
        self.assertNotIn('/post/other/', html)

    def test_external_allowlisted_link_shows_its_host(self):
        html = guardrails.render_answer_html('[official site](https://www.uefa.com/x)', self.SOURCES)
        self.assertIn('href="https://www.uefa.com/x"', html)
        self.assertIn('</a> (www.uefa.com)', html)

    def test_redaction(self):
        text = 'Mail me at fan.one+x@example.co.uk or call +44 20 7946 0958. Score was 2-1 in 1999.'
        redacted = guardrails.redact_pii(text)
        self.assertNotIn('example.co.uk', redacted)
        self.assertNotIn('7946', redacted)
        self.assertIn('[email address]', redacted)
        self.assertIn('[phone number]', redacted)
        self.assertIn('2-1 in 1999', redacted)

    @override_settings(ASSISTANT_REDACT_PII=False)
    def test_redaction_can_be_disabled(self):
        self.assertEqual(guardrails.redact_pii('a@b.example'), 'a@b.example')


@ENABLED
class OutboundRedactionTurnTests(TestCase):
    async def test_model_never_sees_typed_contact_details(self):
        reset_cache()
        reader = await sync_to_async(User.objects.create_user)('pii-r', 'pr@test.com', 'Password123!')
        conversation = await Conversation.objects.acreate(user=reader)
        await self.async_client.aforce_login(reader)
        seen = []
        with agent.override(model=text_model('ok', record=seen)):
            await read_stream(await self.async_client.post(
                reverse('assistant:messages', args=[conversation.id]),
                data=json.dumps({'message': 'I am jo@example.com, 07700 900123'}), content_type='application/json',
            ))
        sent = json.dumps([str(m) for m in seen])
        self.assertNotIn('jo@example.com', sent)
        self.assertNotIn('900123', sent)
        # Stored as typed, for the reader's own history.
        stored = await Message.objects.filter(conversation=conversation, role='user').afirst()
        self.assertIn('jo@example.com', stored.content)


@override_settings(ASSISTANT_EMBEDDING_PRICE_PER_MTOK=0.1, ASSISTANT_MONTHLY_BUDGET_USD=1000.0,
                   ASSISTANT_ALLOW_ZERO_PRICE=False)
class EmbeddingMeteringTests(TestCase):
    def embedder(self, user_id=None):
        return PostEmbedder(TestEmbeddingModel(dimensions=8), dimensions=8, usage_user_id=user_id)

    def test_document_and_query_embeddings_are_recorded(self):
        user = User.objects.create_user('emb-u', 'eu@test.com', 'Password123!')
        self.embedder().embed_documents(['one text', 'two text'])
        self.embedder(user.id).embed_query('a question')

        events = list(UsageEvent.objects.order_by('id'))
        self.assertEqual([e.kind for e in events], [UsageEvent.KIND_EMBEDDING] * 2)
        self.assertEqual([e.user_id for e in events], [None, user.id])
        self.assertTrue(all(e.reservation_id and e.input_tokens > 0 for e in events))
        self.assertFalse(UsageReservation.objects.filter(state=UsageReservation.STATE_ACTIVE).exists())

    @override_settings(ASSISTANT_EMBEDDING_PRICE_PER_MTOK=0.0)
    def test_unpriced_embedding_model_is_refused(self):
        with self.assertRaises(EmbeddingRefused):
            self.embedder().embed_query('a question')
        self.assertFalse(UsageEvent.objects.exists())


class RevisionBoundIndexTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.author = make_author('rag-author')
        cls.category = make_category()

    def setUp(self):
        self.embedder = FakeEmbedder()
        self.post = make_post(self.author, self.category, title='Derby report', content=f'<p>{words(40, "derby")}</p>')
        index_post(self.post.id, embedder=self.embedder)

    def test_chunks_carry_the_post_revision(self):
        self.assertEqual(set(PostChunk.objects.filter(post=self.post).values_list('post_revision', flat=True)),
                         {self.post.revision})

    def test_edited_post_serves_no_stale_chunks_until_reindexed(self):
        self.assertTrue(hybrid_search('derby1', embedder=self.embedder))
        self.post.content = f'<p>{words(40, "rewritten")}</p>'
        self.post.save()
        self.assertGreater(self.post.revision, 1)

        self.assertEqual(hybrid_search('derby1', embedder=self.embedder), [])
        self.assertEqual(stale_index_post_ids(), [self.post.id])

        index_post(self.post.id, embedder=self.embedder)
        self.assertTrue(hybrid_search('rewritten1', embedder=self.embedder))
        self.assertEqual(stale_index_post_ids(), [])

    def test_slow_index_job_cannot_overwrite_a_newer_revision(self):
        self.post.content = f'<p>{words(40, "second")}</p>'
        self.post.save()
        original = self.embedder.embed_documents

        def edit_while_embedding(texts):
            # The post is edited again while the provider call is in flight.
            from blog.models import Post
            post = Post.objects.get(pk=self.post.pk)
            post.content = f'<p>{words(40, "third")}</p>'
            post.save()
            return original(texts)

        with mock.patch.object(self.embedder, 'embed_documents', side_effect=edit_while_embedding):
            result = index_post(self.post.id, embedder=self.embedder)

        self.assertEqual(result.action, 'superseded')
        self.assertFalse(PostChunk.objects.filter(post=self.post, content__contains='second1').exists())

    def test_unchanged_text_is_restamped_without_re_embedding(self):
        PostChunk.objects.filter(post=self.post).update(post_revision=0)  # indexed before revisions
        with mock.patch.object(self.embedder, 'embed_documents') as embed:
            result = index_post(self.post.id, embedder=self.embedder)
        embed.assert_not_called()
        self.assertEqual(result.action, 'unchanged')
        self.assertEqual(stale_index_post_ids(), [])
