"""RFR-1 workstream B: atomic accounting (IR-02), possibly billed failures
(IR-03), reservation coverage (IR-04). Offline models only; nothing is sent
to a provider."""
import asyncio
import json
import threading
import time
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connections, transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from pydantic_ai.embeddings import TestEmbeddingModel
from pydantic_ai.exceptions import ModelConnectionError, ModelHTTPError, UserError
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from redis.exceptions import ConnectionError as RedisConnectionError

from assistant import billing, checks, guardrails, ledger, summaries
from assistant import agent as agent_module
from assistant.agent import agent
from assistant.embeddings import EMBEDDING_ATTEMPTS, PostEmbedder
from assistant.models import Conversation, Message, UsageEvent, UsageReservation
from assistant.streaming import prepare_turn, stream_turn

from .agent_helpers import ENABLED, parse_sse, read_stream, reset_cache, text_model, tool_returns
from .test_consolidated_ledger import PRICED, admit_turn

User = get_user_model()


def http_error(status, **kwargs):
    return ModelHTTPError(status_code=status, model_name='test', **kwargs)


def connection_error(phase):
    exc = ModelConnectionError('test', 'synthetic')
    exc.phase = phase
    return exc


class ClassificationTests(SimpleTestCase):
    def test_refused_or_never_sent_is_unbilled(self):
        for exc in [http_error(s) for s in (400, 401, 402, 403, 404, 413, 422, 429)] + [
                connection_error('connect'), connection_error('pool'), UserError('bad config')]:
            with self.subTest(exc=repr(exc)):
                self.assertTrue(billing.confirmed_unbilled(exc))

    def test_everything_else_may_have_been_billed(self):
        for exc in [http_error(s) for s in (408, 409, 500, 502, 503, 504, 529)] + [
                connection_error('read'), connection_error(None), TimeoutError(), RuntimeError('?'),
                asyncio.CancelledError()]:
            with self.subTest(exc=repr(exc)):
                self.assertFalse(billing.confirmed_unbilled(exc))

    def test_groups_need_every_member_unbilled(self):
        self.assertTrue(billing.confirmed_unbilled(ExceptionGroup('g', [http_error(429), http_error(401)])))
        mixed = ExceptionGroup('g', [http_error(429), http_error(500)])
        self.assertFalse(billing.confirmed_unbilled(mixed))
        self.assertEqual(billing.possibly_billed([mixed, http_error(503), http_error(400)]), 2)


def raising(exc, *, first=None, after_tool=False):
    """A model that fails with `exc`, optionally after some text, or only on
    the request that follows a (successful) tool call."""
    async def stream(messages, info: AgentInfo):
        if after_tool and not tool_returns(messages):
            yield {0: DeltaToolCall(name='get_user_profile', json_args='{}', tool_call_id='c1')}
            return
        if first:
            yield first
        raise exc
        yield ''  # pragma: no cover
    return FunctionModel(stream_function=stream)


@ENABLED
@override_settings(ASSISTANT_TURN_TOKEN_LIMIT=20_000, ASSISTANT_MAX_OUTPUT_TOKENS=800)
class FailedTurnTests(TestCase):
    def setUp(self):
        reset_cache()
        self.reader = User.objects.create_user('rfr-r', 'rfr@test.com', 'Password123!')

    async def ask(self, model=None):
        conversation = await Conversation.objects.acreate(user=self.reader)
        await self.async_client.aforce_login(self.reader)

        async def send():
            return await read_stream(await self.async_client.post(
                reverse('assistant:messages', args=[conversation.id]),
                data=json.dumps({'message': 'hi'}), content_type='application/json'))
        if model is None:
            return await send()
        with agent.override(model=model):
            return await send()

    async def test_refused_request_costs_nothing(self):
        events = await self.ask(raising(http_error(429)))
        self.assertEqual(events[-1][0], 'error')
        self.assertFalse(await UsageEvent.objects.aexists())
        self.assertFalse(await UsageReservation.objects.filter(state='active').aexists())

    async def test_ambiguous_failure_is_charged_a_full_reply(self):
        for exc in (http_error(500), connection_error('read'), TimeoutError()):
            with self.subTest(exc=repr(exc)):
                await self.ask(raising(exc))
                event = await UsageEvent.objects.order_by('-id').afirst()
                self.assertEqual((event.outcome, event.estimated, event.output_tokens),
                                 (UsageEvent.OUTCOME_ERROR, True, 800))
                self.assertGreater(event.input_tokens, 0)
                self.assertGreater(event.cost_usd, 0)

    async def test_failure_after_text_is_charged_even_if_the_error_looks_unbilled(self):
        await self.ask(raising(http_error(429), first='Some text '))
        event = await UsageEvent.objects.aget()
        self.assertTrue(event.estimated)
        self.assertGreaterEqual(event.output_tokens, 800)

    async def test_reported_usage_of_finished_requests_is_kept(self):
        await self.ask(raising(http_error(400), after_tool=True))
        event = await UsageEvent.objects.aget()
        # The first request finished and was reported; the second was refused.
        self.assertEqual(event.estimated, False)
        self.assertGreater(event.input_tokens, 0)
        self.assertGreater(event.cost_usd, 0)

    async def test_turn_deadline_ends_a_stalled_reply_and_charges_it(self):
        async def stream(messages, info):
            yield 'Beginning '
            await asyncio.sleep(30)
        started = time.monotonic()
        with override_settings(ASSISTANT_TURN_TIMEOUT_SECONDS=1):
            events = await self.ask(FunctionModel(stream_function=stream))
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(events[-1][0], 'error')
        event = await UsageEvent.objects.aget()
        self.assertEqual((event.outcome, event.estimated), (UsageEvent.OUTCOME_ERROR, True))

    async def test_fallback_after_an_ambiguous_failure_charges_both_models(self):
        real = agent_module.FallbackModel

        def fake_pair(primary, fallback, **kwargs):
            return real(raising(http_error(503)), text_model('Hello from the second'), **kwargs)

        with override_settings(ASSISTANT_FALLBACK_MODEL='test'), \
                mock.patch.object(agent_module, 'FallbackModel', fake_pair):
            events = await self.ask()
        self.assertEqual(events[-1][0], 'done')
        event = await UsageEvent.objects.aget()
        self.assertEqual((event.outcome, event.estimated), (UsageEvent.OUTCOME_COMPLETE, True))
        self.assertGreater(event.output_tokens, 800)

    async def test_fallback_after_a_refusal_charges_one(self):
        real = agent_module.FallbackModel

        def fake_pair(primary, fallback, **kwargs):
            return real(raising(http_error(429)), text_model('Hello'), **kwargs)

        with override_settings(ASSISTANT_FALLBACK_MODEL='test'), \
                mock.patch.object(agent_module, 'FallbackModel', fake_pair):
            await self.ask()
        event = await UsageEvent.objects.aget()
        self.assertFalse(event.estimated)
        self.assertLess(event.output_tokens, 800)

    async def test_cancelled_stream_keeps_reported_usage_of_earlier_requests(self):
        async def stream(messages, info):
            if not tool_returns(messages):
                yield {0: DeltaToolCall(name='get_user_profile', json_args='{}', tool_call_id='c1')}
                return
            yield 'Partial '
            await asyncio.sleep(60)
        conversation = await Conversation.objects.acreate(user=self.reader)
        await guardrails.aacquire_stream_lock(self.reader.id)
        reservation = await sync_to_async(admit_turn)(self.reader.id)
        turn = await sync_to_async(prepare_turn)(conversation, self.reader.id, 'hi', reservation.pk)
        generator = stream_turn(turn)
        with agent.override(model=FunctionModel(stream_function=stream)):
            async for chunk in generator:
                if parse_sse(chunk)[-1][0] == 'delta':
                    break
            await asyncio.wait_for(generator.aclose(), timeout=5)
        event = await UsageEvent.objects.aget()
        self.assertEqual((event.outcome, event.estimated), (UsageEvent.OUTCOME_CANCELLED, True))
        # Two requests' worth of input, but not a full-length reply.
        self.assertGreater(event.input_tokens, 1000)
        self.assertLess(event.output_tokens, 800)

    async def test_cache_outage_refuses_cleanly(self):
        conversation = await Conversation.objects.acreate(user=self.reader)
        await self.async_client.aforce_login(self.reader)
        with mock.patch.object(guardrails.cache, 'add', side_effect=RedisConnectionError('down')):
            response = await self.async_client.post(
                reverse('assistant:messages', args=[conversation.id]),
                data=json.dumps({'message': 'hi'}), content_type='application/json')
        self.assertEqual((response.status_code, json.loads(response.content)['error']), (503, 'unavailable'))
        self.assertFalse(await Message.objects.aexists())


@PRICED
class ReservationTests(TestCase):
    def setUp(self):
        reset_cache()
        self.user = User.objects.create_user('rfr-res', 'rr@test.com', 'Password123!')

    def test_turn_reserves_tool_loop_overshoot_and_the_fallback(self):
        with override_settings(ASSISTANT_MAX_OUTPUT_TOKENS=800):
            one = guardrails.turn_cost_tokens()
            with override_settings(ASSISTANT_FALLBACK_MODEL='function:other'):
                both = guardrails.turn_cost_tokens()
            reservation = UsageReservation.objects.get(pk=guardrails.admit_turn(self.user.id))
        self.assertEqual((one, both), (40_800, 81_600))
        self.assertEqual(reservation.reserved_usd, Decimal('0.081600'))
        self.assertEqual(reservation.reserved_tokens, 20_000)  # the daily allowance is unchanged

    def expire(self, reservation):
        UsageReservation.objects.filter(pk=reservation.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        ledger.reconcile_expired()

    def test_late_usage_above_the_expired_charge_is_added_once(self):
        reservation = admit_turn(self.user.id)
        self.expire(reservation)
        before = ledger.settled_month_cost()
        event = ledger.settle(reservation.pk, input_tokens=5, output_tokens=30_000, cost_usd=Decimal('0.06'))
        self.assertEqual((event.outcome, event.adjusts_reservation, event.cost_usd),
                         (UsageEvent.OUTCOME_ADJUSTED, reservation.pk, Decimal('0.020000')))
        self.assertEqual((event.input_tokens, event.output_tokens), (0, 10_005))  # 30,005 less the 20,000 charged
        self.assertIsNone(ledger.settle(reservation.pk, input_tokens=5, output_tokens=30_000, cost_usd=1))
        self.assertEqual(ledger.settled_month_cost() - before, Decimal('0.02'))

    def test_provider_report_corrects_an_estimate_but_never_lowers_it(self):
        reservation = admit_turn(self.user.id)
        ledger.settle(reservation.pk, input_tokens=100, output_tokens=100, cost_usd=Decimal('0.01'),
                      outcome=UsageEvent.OUTCOME_ERROR, estimated=True)
        def report(output_tokens, cost, *flags):
            call_command('assistant_reconcile', '--reservation', str(reservation.pk), '--input-tokens', '100',
                         '--output-tokens', str(output_tokens), '--cost-usd', cost, *flags, stdout=StringIO())
            return ledger.settled_month_cost()

        self.assertEqual(report(50, '0.001', '--apply'), Decimal('0.01'))  # lower: nothing is credited back
        self.assertEqual(report(300, '0.03'), Decimal('0.01'))  # report only
        self.assertEqual(report(300, '0.03', '--apply'), Decimal('0.03'))
        self.assertEqual(report(300, '0.05', '--apply'), Decimal('0.03'))  # once
        self.assertEqual(sum(e.input_tokens + e.output_tokens for e in UsageEvent.objects.all()), 400)

    def test_exact_usage_is_never_adjusted(self):
        reservation = admit_turn(self.user.id)
        ledger.settle(reservation.pk, input_tokens=1, output_tokens=1, cost_usd=Decimal('0.01'))
        self.assertIsNone(ledger.reconcile_usage(reservation.pk, input_tokens=9, output_tokens=9, cost_usd=1))

    def test_spend_over_a_month_boundary_counts_in_the_month_it_settles(self):
        reservation = admit_turn(self.user.id)
        first = timezone.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        UsageReservation.objects.filter(pk=reservation.pk).update(created_at=first - timedelta(seconds=5))
        self.assertEqual(ledger.reserved_month_cost(), Decimal('0.04'))  # still held in the new month
        ledger.settle(reservation.pk, input_tokens=1, output_tokens=1, cost_usd=Decimal('0.01'))
        self.assertEqual(ledger.settled_month_cost(), Decimal('0.01'))

    @override_settings(ASSISTANT_TURN_TIMEOUT_SECONDS=400)
    def test_check_refuses_a_turn_longer_than_its_reservation(self):
        self.assertIn('assistant.E006', {m.id for m in checks.check_embedding_settings(None)})


@override_settings(ASSISTANT_EMBEDDING_PRICE_PER_MTOK=0.1, ASSISTANT_MONTHLY_BUDGET_USD=1000.0,
                   ASSISTANT_ALLOW_ZERO_PRICE=False)
class EmbeddingFailureTests(TestCase):
    def embed(self, exc):
        embedder = PostEmbedder(TestEmbeddingModel(dimensions=8), dimensions=8)
        with mock.patch.object(embedder, '_embedder') as inner:
            inner.embed_documents_sync.side_effect = exc
            with self.assertRaises(type(exc)):
                embedder.embed_documents(['日本語のテキスト'])

    def test_ambiguous_failure_charges_every_sdk_attempt(self):
        self.embed(http_error(500))
        event = UsageEvent.objects.get()
        self.assertEqual((event.estimated, event.input_tokens),
                         (True, len('日本語のテキスト'.encode()) * EMBEDDING_ATTEMPTS))

    def test_refused_request_is_free(self):
        self.embed(http_error(401))
        self.assertFalse(UsageEvent.objects.exists())


class LedgerLockTests(TransactionTestCase):
    """Real PostgreSQL transactions (IR-02)."""

    def in_thread(self, fn):
        done = threading.Event()
        box = []

        def body():
            try:
                box.append(fn())
            finally:
                connections.close_all()
                done.set()
        thread = threading.Thread(target=body)
        thread.start()
        self.addCleanup(thread.join, 30)
        return done, box

    @PRICED
    def test_every_ledger_write_waits_for_an_admission_in_progress(self):
        reservation = admit_turn(None)
        stale = admit_turn(None)
        UsageReservation.objects.filter(pk=stale.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        writes = {
            'settle': lambda: ledger.settle(reservation.pk, input_tokens=1, output_tokens=1, cost_usd=1),
            'expire': lambda: ledger.reconcile_expired(),
            'unreserved': lambda: ledger.record_unreserved(
                None, UsageEvent.KIND_TURN, input_tokens=1, output_tokens=1, cost_usd=1),
        }
        waiting = {}
        with transaction.atomic():
            ledger.lock()
            for name, write in writes.items():
                waiting[name] = self.in_thread(write)
            time.sleep(1)
            for name, (done, _) in waiting.items():
                self.assertFalse(done.is_set(), name)
            self.assertFalse(UsageEvent.objects.exists())
        for name, (done, _) in waiting.items():
            self.assertTrue(done.wait(30), name)
        self.assertEqual(UsageEvent.objects.count(), 3)

    @PRICED
    @override_settings(ASSISTANT_MONTHLY_BUDGET_USD=0.4)
    def test_admissions_and_settlements_together_never_pass_the_cap(self):
        """Each call reserves $0.04 and settles for all of it, so at no moment
        may settled plus reserved spend exceed $0.40."""
        stop, over, errors = threading.Event(), [], []

        def watch():
            try:
                while not stop.is_set():
                    with transaction.atomic():
                        ledger.lock()
                        total = ledger.settled_month_cost() + ledger.reserved_month_cost()
                    if total > Decimal('0.4'):
                        over.append(total)
            finally:
                connections.close_all()

        def worker():
            try:
                for _ in range(4):
                    try:
                        reservation = admit_turn(None)
                    except ledger.AdmissionRefused:
                        continue
                    for _ in range(2):  # settling twice records once
                        ledger.settle(reservation.pk, input_tokens=0, output_tokens=20_000,
                                      cost_usd=reservation.reserved_usd)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                connections.close_all()

        watcher = threading.Thread(target=watch)
        watcher.start()
        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        stop.set()
        watcher.join(30)
        self.assertEqual((errors, over), ([], []))
        self.assertEqual(ledger.settled_month_cost(), Decimal('0.4'))
        self.assertEqual(UsageEvent.objects.count(), 10)


class SummaryFailureTests(SimpleTestCase):
    def test_summary_requests_are_single_attempts(self):
        import inspect

        self.assertIn("'max_retries': 0", inspect.getsource(summaries))
        self.assertEqual(agent_module.model_settings()['max_retries'], 0)
