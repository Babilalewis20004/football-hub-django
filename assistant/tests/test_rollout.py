"""Phase 5 hardening: percentage rollout, refusal counters, the stats
command, stale-reply cleanup, the offline load-test model and its checks."""
import json
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from assistant import guardrails, loadtest
from assistant.agent import agent, get_model
from assistant.checks import check_embedding_settings
from assistant.loadtest import LOADTEST_MODEL
from assistant.models import Conversation, Message
from assistant.streaming import prepare_turn
from chat.models import ChatSession

from .agent_helpers import ENABLED, read_stream, reset_cache, text_model

User = get_user_model()


def make_user(username, **extra):
    return User.objects.create_user(username=username, email=f'{username}@test.com', password='Password123!', **extra)


class RolloutBucketTests(SimpleTestCase):
    def test_buckets_are_stable_in_range_and_spread(self):
        buckets = [guardrails.rollout_bucket(user_id) for user_id in range(1, 2001)]

        self.assertEqual(buckets, [guardrails.rollout_bucket(user_id) for user_id in range(1, 2001)])
        self.assertTrue(all(0 <= b < 100 for b in buckets))
        # Roughly uniform: each tenth of the range holds ~10% of users.
        for decile in range(10):
            share = sum(decile * 10 <= b < decile * 10 + 10 for b in buckets) / len(buckets)
            self.assertTrue(0.06 < share < 0.14, (decile, share))

    def test_buckets_depend_on_the_secret_key(self):
        # Not derivable from the user id alone.
        with override_settings(SECRET_KEY='another-secret-key-for-this-test-only-0123456789'):
            other = [guardrails.rollout_bucket(user_id) for user_id in range(1, 51)]
        self.assertNotEqual(other, [guardrails.rollout_bucket(user_id) for user_id in range(1, 51)])


@ENABLED
class RolloutAccessTests(TestCase):
    def setUp(self):
        reset_cache()
        self.reader = make_user('reader')
        self.bucket = guardrails.rollout_bucket(self.reader.pk)

    def test_percentage_gates_readers_by_bucket(self):
        with override_settings(ASSISTANT_ROLLOUT_PERCENT=self.bucket):
            self.assertFalse(guardrails.can_use_assistant(self.reader))
        with override_settings(ASSISTANT_ROLLOUT_PERCENT=self.bucket + 1):
            self.assertTrue(guardrails.can_use_assistant(self.reader))

    def test_raising_the_percentage_never_drops_anyone(self):
        users = [make_user(f'reader-{n}') for n in range(30)]
        admitted_before = set()
        for percent in range(0, 101, 10):
            with override_settings(ASSISTANT_ROLLOUT_PERCENT=percent):
                admitted = {u.pk for u in users if guardrails.can_use_assistant(u)}
            self.assertLessEqual(admitted_before, admitted, percent)
            admitted_before = admitted
        self.assertEqual(len(admitted_before), len(users))

    @override_settings(ASSISTANT_ROLLOUT_PERCENT=0)
    def test_staff_always_get_it_and_switches_still_win(self):
        staff = make_user('staffer', is_staff=True)

        self.assertTrue(guardrails.can_use_assistant(staff))
        self.assertFalse(guardrails.can_use_assistant(self.reader))
        with override_settings(ASSISTANT_ROLLOUT_PERCENT=100, ASSISTANT_STAFF_ONLY=True):
            self.assertFalse(guardrails.can_use_assistant(self.reader))
        with override_settings(ASSISTANT_ROLLOUT_PERCENT=100, ASSISTANT_ENABLED=False):
            self.assertFalse(guardrails.can_use_assistant(staff))

    def test_api_and_widget_follow_the_rollout(self):
        self.client.force_login(self.reader)

        with override_settings(ASSISTANT_ROLLOUT_PERCENT=self.bucket):
            self.assertEqual(self.client.get(reverse('assistant:conversations')).status_code, 404)
            self.assertContains(self.client.get(reverse('home')), 'js/chat_widget.js')
        with override_settings(ASSISTANT_ROLLOUT_PERCENT=self.bucket + 1):
            self.assertEqual(self.client.get(reverse('assistant:conversations')).status_code, 200)
            self.assertContains(self.client.get(reverse('home')), 'data-mode="assistant"')

    def test_login_prompt_only_once_the_rollout_is_complete(self):
        # Logged out, we can't know a visitor's bucket: advertising the
        # assistant to them only makes sense once everyone has it.
        with override_settings(ASSISTANT_ROLLOUT_PERCENT=99):
            response = self.client.get(reverse('home'))
            self.assertContains(response, 'js/chat_widget.js')
            self.assertNotContains(response, 'data-mode="login"')
        with override_settings(ASSISTANT_ROLLOUT_PERCENT=100):
            self.assertContains(self.client.get(reverse('home')), 'data-mode="login"')


@ENABLED
class RejectionCounterTests(TestCase):
    def setUp(self):
        reset_cache()
        self.reader = make_user('reader')

    def today(self):
        return guardrails.rejection_counts(timezone.now().date())

    async def ask(self, conversation, text='hi'):
        return await self.async_client.post(
            reverse('assistant:messages', args=[conversation.id]),
            data=json.dumps({'message': text}), content_type='application/json',
        )

    @override_settings(ASSISTANT_RATE_LIMIT_PER_MINUTE=1)
    async def test_refusals_are_counted_per_code(self):
        conversation = await Conversation.objects.acreate(user=self.reader)
        await self.async_client.aforce_login(self.reader)

        with agent.override(model=text_model('ok')):
            await read_stream(await self.ask(conversation))
            limited = await self.ask(conversation)
        await guardrails.aacquire_stream_lock(self.reader.id)
        with override_settings(ASSISTANT_RATE_LIMIT_PER_MINUTE=100):
            busy = await self.ask(conversation)
        with override_settings(ASSISTANT_MONTHLY_BUDGET_USD=0.0):
            unavailable = await self.ask(conversation)

        self.assertEqual([r.status_code for r in (limited, busy, unavailable)], [429, 429, 503])
        counts = await sync_to_async(self.today)()
        self.assertEqual(counts, {'rate_limited': 1, 'daily_budget': 0, 'unavailable': 1, 'busy': 1})

    async def test_bad_input_is_not_a_refusal(self):
        conversation = await Conversation.objects.acreate(user=self.reader)
        await self.async_client.aforce_login(self.reader)

        self.assertEqual((await self.ask(conversation, '   ')).status_code, 400)
        self.assertEqual(sum((await sync_to_async(self.today)()).values()), 0)

    async def test_a_broken_cache_never_breaks_the_refusal(self):
        with mock.patch.object(guardrails.cache, 'aadd', side_effect=ConnectionError('redis down')):
            await guardrails.arecord_rejection('busy')  # no exception
        await guardrails.arecord_rejection('not-a-code')
        self.assertEqual(sum((await sync_to_async(self.today)()).values()), 0)


@ENABLED
class StatsCommandTests(TestCase):
    def setUp(self):
        reset_cache()
        self.reader = make_user('reader')
        conversation = Conversation.objects.create(user=self.reader)
        replies = [
            dict(status='complete', feedback=1, latency_ms=1000, input_tokens=100, output_tokens=50,
                 cost_usd=Decimal('0.01')),
            dict(status='complete', feedback=-1, latency_ms=3000, input_tokens=200, output_tokens=60,
                 cost_usd=Decimal('0.02')),
            dict(status='error'),
            dict(status='cancelled'),
        ]
        for fields in replies:
            Message.objects.create(conversation=conversation, role='assistant', **fields)
        Message.objects.create(conversation=conversation, role='user', content='private-question-text')
        old = Message.objects.create(conversation=conversation, role='assistant', status='complete')
        Message.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=30))
        ChatSession.objects.create(visitor=self.reader, conversation=conversation)
        guardrails.cache.set(guardrails.rejection_key(timezone.now().date(), 'rate_limited'), 2)

    def run_stats(self, *args):
        out = StringIO()
        call_command('assistant_stats', *args, stdout=out)
        return out.getvalue()

    def test_json_figures_for_today(self):
        summary = json.loads(self.run_stats('--days', '3', '--json'))

        self.assertEqual(len(summary['days']), 3)
        self.assertEqual(summary['days'][0]['turns'], 0)
        today = summary['days'][-1]
        self.assertEqual(today['day'], timezone.localdate().isoformat())
        self.assertEqual(
            {k: today[k] for k in ('turns', 'users', 'error_rate_pct', 'cancel_rate_pct', 'thumbs_up',
                                   'thumbs_down', 'thumbs_down_rate_pct', 'input_tokens', 'output_tokens',
                                   'handoffs', 'refused_rate_pct')},
            {'turns': 4, 'users': 1, 'error_rate_pct': 25.0, 'cancel_rate_pct': 25.0, 'thumbs_up': 1,
             'thumbs_down': 1, 'thumbs_down_rate_pct': 50.0, 'input_tokens': 300, 'output_tokens': 110,
             'handoffs': 1, 'refused_rate_pct': round(100 * 2 / 6, 1)},
        )
        self.assertEqual(today['spend_usd'], 0.03)
        self.assertEqual((today['latency_p50_ms'], today['latency_p95_ms']), (1000, 3000))
        self.assertEqual(today['refused']['rate_limited'], 2)
        self.assertEqual(summary['rollout']['percent'], 100)

    def test_table_output_and_argument_checks(self):
        output = self.run_stats('--days', '1')

        self.assertIn('Rollout: enabled=True', output)
        self.assertIn(timezone.localdate().isoformat(), output)
        self.assertIn('rate_limited=2', output)
        self.assertNotIn('private-question-text', output)  # aggregates only
        with self.assertRaises(CommandError):
            self.run_stats('--days', '0')


@ENABLED
class StaleReplyCleanupTests(TestCase):
    def test_new_turn_closes_the_users_dead_streaming_replies(self):
        reader, other = make_user('reader'), make_user('other')
        old = Conversation.objects.create(user=reader)
        dead = Message.objects.create(conversation=old, role='assistant', status='streaming')
        theirs = Message.objects.create(
            conversation=Conversation.objects.create(user=other), role='assistant', status='streaming',
        )

        turn = prepare_turn(Conversation.objects.create(user=reader), reader.id, 'hello')

        dead.refresh_from_db()
        theirs.refresh_from_db()
        self.assertEqual(dead.status, 'error')
        self.assertEqual(theirs.status, 'streaming')  # another user's live stream
        self.assertEqual(Message.objects.get(pk=turn.assistant_message_id).status, 'streaming')


class LoadTestModelTests(SimpleTestCase):
    @override_settings(ASSISTANT_MODEL=LOADTEST_MODEL, ASSISTANT_ALLOW_LOADTEST_MODEL=False,
                       ASSISTANT_FALLBACK_MODEL='')
    def test_offline_model_needs_the_explicit_flag(self):
        self.assertEqual(get_model(), LOADTEST_MODEL)  # unresolvable id, never the fake answer
        self.assertEqual([e.id for e in check_embedding_settings(None)], ['assistant.E004'])

        with override_settings(ASSISTANT_ALLOW_LOADTEST_MODEL=True):
            self.assertEqual(get_model().model_name, LOADTEST_MODEL)
            self.assertEqual(check_embedding_settings(None), [])

    def test_rollout_percent_must_be_a_percentage(self):
        for percent, ids in ((-1, ['assistant.E005']), (0, []), (100, []), (101, ['assistant.E005'])):
            with override_settings(ASSISTANT_ROLLOUT_PERCENT=percent):
                self.assertEqual([e.id for e in check_embedding_settings(None)], ids, percent)


@ENABLED
class LoadTestModelStreamTests(TestCase):
    async def test_a_load_test_turn_runs_end_to_end(self):
        reset_cache()
        reader = await sync_to_async(make_user)('reader')
        conversation = await Conversation.objects.acreate(user=reader)
        await self.async_client.aforce_login(reader)

        with override_settings(ASSISTANT_MODEL=LOADTEST_MODEL, ASSISTANT_ALLOW_LOADTEST_MODEL=True), \
                mock.patch.object(loadtest, 'CHUNK_DELAY_SECONDS', 0):
            events = await read_stream(await self.async_client.post(
                reverse('assistant:messages', args=[conversation.id]),
                data=json.dumps({'message': 'Who won?'}), content_type='application/json',
            ))

        names = [name for name, _ in events]
        self.assertEqual(names[0], 'meta')
        self.assertIn('tool', names)
        self.assertGreater(names.count('delta'), 10)
        self.assertEqual(names[-1], 'done')
        reply = await Message.objects.aget(conversation=conversation, role='assistant')
        self.assertEqual((reply.status, reply.model), ('complete', LOADTEST_MODEL))
        self.assertTrue(reply.content.startswith('Load test reply.'))
