"""Stage 12-E, E7: what leaves for the providers, which answers are accepted,
what a reply costs that never starts, and bounded lists (N-11, N-28, R-08).

Offline fakes only; nothing here reaches a provider."""
import asyncio
import importlib
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from asgiref.sync import sync_to_async
from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from pydantic_ai.embeddings import TestEmbeddingModel
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from assistant import guardrails, ledger
from assistant.agent import agent
from assistant.embeddings import EmbeddingRejected, PostEmbedder
from assistant.indexing import index_post
from assistant.memory import build_history
from assistant.models import Conversation, Message, PostChunk, UsageEvent, UsageReservation
from assistant.retrieval import hybrid_search
from assistant.streaming import prepare_turn, stream_turn
from assistant.summaries import summarize_conversation
from assistant.tasks import index_post_job
from core.tests.logs import captured_logs

from .agent_helpers import ENABLED, read_stream, reset_cache, text_model, tool_returns, tool_then_text_model
from .helpers import FakeEmbedder, make_author, make_category, make_post, words

User = get_user_model()
EMAIL, PHONE = 'jo.fan@example.com', '+44 20 7946 0958'
SEARCHABLE = override_settings(ASSISTANT_EMBEDDING_MODEL='test:fake')


@ENABLED
class AssistantCase(TestCase):
    def setUp(self):
        reset_cache()
        self.reader = User.objects.create_user('e7-reader', 'e7@example.test', 'Password123!')
        self.conversation = Conversation.objects.create(user=self.reader)

    async def post(self, path, body):
        return await self.async_client.post(path, data=body, content_type='application/json')

    async def ask(self, text='Who won?', conversation=None):
        await self.async_client.aforce_login(self.reader)
        conversation = conversation or self.conversation
        return await self.post(reverse('assistant:messages', args=[conversation.id]), json.dumps({'message': text}))

    def add_turn(self, question, answer):
        Message.objects.create(conversation=self.conversation, role='user', content=question)
        return Message.objects.create(conversation=self.conversation, role='assistant', content=answer)

    def assertMasked(self, sent):
        self.assertNotIn(EMAIL, sent)
        self.assertNotIn('7946', sent)
        self.assertIn('[email address]', sent)


class OutgoingTextTests(AssistantCase):
    """The question was masked before; what repeats it was not."""

    def test_history_replies_and_the_summary_are_masked(self):
        self.add_turn('Remember my address', f'Noted: {EMAIL}, {PHONE}.')
        self.conversation.summary = f'The reader is {EMAIL}, {PHONE}.'

        history = build_history(self.conversation)

        self.assertMasked(repr(history.messages))
        self.assertMasked(history.summary)
        self.assertIn(EMAIL, Message.objects.get(role='assistant').content, 'stored text stays as it was')

    def test_the_summary_request_is_masked(self):
        Conversation.objects.filter(pk=self.conversation.pk).update(summary=f'Reader: {EMAIL}, {PHONE}')
        self.add_turn(f'I am {EMAIL}', f'Hello {EMAIL}, {PHONE}')
        self.add_turn('q-new', 'a-new')
        sent = []

        def respond(messages, info):
            sent.append(repr(messages))
            return ModelResponse(parts=[TextPart('Likes\x00 Arsenal.')])

        self.assertEqual(
            summarize_conversation(self.conversation.id, model=FunctionModel(function=respond), budget=5), 'summarized')
        self.assertMasked(sent[0])
        self.conversation.refresh_from_db()
        self.assertEqual(self.conversation.summary, 'Likes Arsenal.')

    @SEARCHABLE
    async def test_the_search_text_is_masked(self):
        searched = []

        def search(query, **kwargs):
            searched.append(query)
            return []

        model = tool_then_text_model('search_articles', {'query': f'Haaland\x00 {EMAIL} {PHONE}'}, 'Nothing found.')
        with mock.patch('assistant.agent.hybrid_search', search), agent.override(model=model):
            events = await read_stream(await self.ask())

        self.assertEqual(events[-1][0], 'done')
        self.assertMasked(searched[0])
        self.assertNotIn('\x00', searched[0])

    async def test_the_favourite_team_is_masked(self):
        await User.objects.filter(pk=self.reader.pk).aupdate(favorite_team=f'Arsenal {EMAIL}')
        seen = []
        with agent.override(model=tool_then_text_model('get_user_profile', {}, 'Arsenal.', record=seen)):
            await read_stream(await self.ask())

        profile = tool_returns(seen[-1])[0].content
        self.assertIn('Arsenal', profile)
        self.assertNotIn(EMAIL, profile)

    async def test_a_character_the_database_cannot_store_does_not_break_a_reply(self):
        with agent.override(model=tool_then_text_model('get_article', {'slug': 'x\x00y'}, 'City\x00 won.')):
            events = await read_stream(await self.ask())

        self.assertEqual(events[-1][0], 'done')
        self.assertEqual((await Message.objects.aget(role='assistant')).content, 'City won.')

    async def test_an_emoji_split_between_two_pieces_does_not_break_a_reply(self):
        with agent.override(model=text_model('Goal \ud83d', '\ude00 for City \ud83d')):
            events = await read_stream(await self.ask())

        self.assertEqual(events[-1][0], 'done')
        reply = await Message.objects.aget(role='assistant')
        self.assertEqual(reply.content, 'Goal \U0001f600 for City \ufffd')
        self.assertIn('\U0001f600', reply.content_html)


class AnswerModel(TestEmbeddingModel):
    """A provider that answers every request with `answer(texts)`."""
    __test__ = False

    def __init__(self, answer):
        super().__init__(dimensions=4)
        self.answer = answer

    async def embed(self, inputs, **kwargs):
        result = await super().embed(inputs, **kwargs)
        texts = [inputs] if isinstance(inputs, str) else inputs
        return type(result)(embeddings=self.answer(texts), inputs=result.inputs, input_type=result.input_type,
                            model_name=result.model_name, provider_name=result.provider_name, usage=result.usage)


GOOD = [0.5, 0.1, 0.0, 0.2]
UNUSABLE = {
    'one too few': lambda texts: [GOOD] * (len(texts) - 1),
    'one too many': lambda texts: [GOOD] * (len(texts) + 1),
    'none': lambda texts: [],
    'not a number': lambda texts: [GOOD] * (len(texts) - 1) + [[0.1, float('nan'), 0, 0]],
    'infinite': lambda texts: [GOOD] * (len(texts) - 1) + [[float('inf'), 0, 0, 0]],
    'without direction': lambda texts: [GOOD] * (len(texts) - 1) + [[0, 0, 0, 0]],
    'too short': lambda texts: [GOOD] * (len(texts) - 1) + [[0.1, 0.2]],
}


@override_settings(ASSISTANT_EMBEDDING_PRICE_PER_MTOK=0.1, ASSISTANT_MONTHLY_BUDGET_USD=1000.0)
class EmbeddingAnswerTests(TestCase):

    def embedder(self, answer):
        return PostEmbedder(AnswerModel(answer), dimensions=4)

    def test_a_good_answer_is_accepted(self):
        embedder = self.embedder(lambda texts: [GOOD] * len(texts))
        self.assertEqual(embedder.embed_documents(['a', 'b']), [GOOD, GOOD])
        self.assertEqual(embedder.embed_query('a'), GOOD)

    def test_an_unusable_answer_is_rejected_and_still_charged_once(self):
        for name, answer in UNUSABLE.items():
            with self.subTest(name):
                before = UsageEvent.objects.count()
                with self.assertRaises(EmbeddingRejected):
                    self.embedder(answer).embed_documents(['a', 'b', 'c'])
                self.assertEqual(UsageEvent.objects.count(), before + 1)
                with self.assertRaises(EmbeddingRejected):
                    self.embedder(answer).embed_query('a')

    def test_nothing_is_replaced_by_an_unusable_answer(self):
        post = make_post(make_author(), make_category(), title='Derby', content=words(700, 'old'))
        index_post(post.id, embedder=FakeEmbedder())
        before = list(PostChunk.objects.order_by('pk').values_list('pk', 'content_hash'))
        post.content = words(700, 'new')
        post.save()

        broken = FakeEmbedder()
        embed = broken.embed_documents
        broken.embed_documents = lambda texts: embed(texts)[:-1]
        with self.assertRaises(ValueError):
            index_post(post.id, embedder=broken)

        self.assertEqual(list(PostChunk.objects.order_by('pk').values_list('pk', 'content_hash')), before)
        # Kept, but not served: they belong to the earlier revision.
        self.assertEqual(hybrid_search('old1', embedder=FakeEmbedder()), [])

    def test_the_job_does_not_pay_for_the_same_answer_again(self):
        post = make_post(make_author(), make_category(), title='Derby', content=words(20))
        with mock.patch('assistant.indexing.get_embedder', return_value=self.embedder(UNUSABLE['none'])), \
                self.assertLogs('assistant', 'ERROR'):
            self.assertEqual(index_post_job(post.id), 'rejected')  # a return: RQ retries only errors


class RejectedSearchTests(AssistantCase):

    @SEARCHABLE
    async def test_the_reply_goes_on_without_the_articles(self):
        def search(query, **kwargs):
            raise EmbeddingRejected('zero')

        seen = []
        model = tool_then_text_model('search_articles', {'query': 'Haaland'}, 'From what I know…', record=seen)
        with mock.patch('assistant.agent.hybrid_search', search), agent.override(model=model):
            events = await read_stream(await self.ask())

        self.assertEqual(events[-1][0], 'done')
        self.assertIn('unavailable', tool_returns(seen[-1])[0].content)


class StartOfReplyTests(AssistantCase):
    """Admission holds the worst-case price of a reply. Until R-08, a reader
    who left before the first byte was charged all of it."""

    async def _admitted(self):
        with agent.override(model=text_model('City.')):
            response = await self.ask()
        self.assertEqual(response.status_code, 200)
        return response, await UsageReservation.objects.aget()

    async def _lapse(self):
        await UsageReservation.objects.aupdate(expires_at=timezone.now() - timedelta(seconds=1))

    async def _started(self):
        """A reply whose first event has been sent, without the HTTP layers
        around it (closing those closes the stream only at a later moment)."""
        self.assertTrue(await guardrails.aacquire_stream_lock(self.reader.id))
        reservation_id = await sync_to_async(guardrails.admit_turn)(self.reader.id)
        turn = await sync_to_async(prepare_turn)(self.conversation, self.reader.id, 'Who won?', reservation_id)
        stream = stream_turn(turn)
        self.assertIn(b'event: meta', await anext(stream))
        return stream, await UsageReservation.objects.aget()

    async def test_a_reply_that_never_starts_costs_nothing(self):
        _, reservation = await self._admitted()
        self.assertIsNone(reservation.begun_at)
        self.assertLessEqual(reservation.expires_at, timezone.now() + timedelta(seconds=guardrails.BEGIN_WITHIN_SECONDS))
        self.assertGreater(await sync_to_async(ledger.reserved_month_cost)(), 0)

        await self._lapse()
        self.assertEqual(await sync_to_async(ledger.reconcile_expired)(), 1)

        await reservation.arefresh_from_db()
        self.assertEqual(reservation.state, UsageReservation.STATE_SETTLED)
        self.assertEqual(await sync_to_async(ledger.reserved_month_cost)(), 0)
        self.assertFalse(await UsageEvent.objects.aexists())

    async def test_a_late_start_asks_no_provider_and_frees_no_foreign_lock(self):
        response, reservation = await self._admitted()
        await self._lapse()

        asked = []
        with agent.override(model=text_model('City.', record=asked)):
            events = await read_stream(response)

        self.assertEqual([(name, data['code']) for name, data in events], [('error', 'unavailable')])
        self.assertEqual(asked, [])
        self.assertEqual((await Message.objects.aget(role='assistant')).status, Message.STATUS_ERROR)
        self.assertFalse(await UsageEvent.objects.aexists())
        await reservation.arefresh_from_db()
        self.assertEqual(reservation.state, UsageReservation.STATE_SETTLED)
        self.assertFalse(await guardrails.aacquire_stream_lock(self.reader.id))

    async def test_from_its_start_a_reply_is_charged_and_held_in_full(self):
        stream, reservation = await self._started()
        self.assertIsNotNone(reservation.begun_at)
        self.assertGreater(reservation.expires_at, timezone.now() + timedelta(seconds=120))

        await self._lapse()  # as if its process had died
        self.assertEqual(await sync_to_async(ledger.reconcile_expired)(), 1)
        event = await UsageEvent.objects.aget()
        self.assertEqual((event.outcome, event.cost_usd), (UsageEvent.OUTCOME_EXPIRED, reservation.reserved_usd))
        await stream.aclose()

    async def test_a_reader_who_leaves_at_the_first_event_owes_nothing(self):
        stream, _ = await self._started()
        await asyncio.wait_for(stream.aclose(), timeout=5)

        self.assertFalse(await UsageReservation.objects.filter(state='active').aexists())
        self.assertFalse(await UsageEvent.objects.aexists())  # no provider was asked yet
        self.assertTrue(await guardrails.aacquire_stream_lock(self.reader.id))

    async def test_the_lock_is_short_until_the_reply_starts(self):
        with mock.patch.object(guardrails.cache, 'aadd', wraps=guardrails.cache.aadd) as add, \
                mock.patch.object(guardrails.cache, 'atouch', wraps=guardrails.cache.atouch) as touch:
            response, _ = await self._admitted()
            self.assertEqual(add.await_args_list[0].kwargs['timeout'], guardrails.BEGIN_WITHIN_SECONDS)
            touch.assert_not_awaited()
            with agent.override(model=text_model('City.')):
                await read_stream(response)
            self.assertEqual(touch.await_args.args[1], guardrails.STREAM_LOCK_SECONDS)
        self.assertTrue(await guardrails.aacquire_stream_lock(self.reader.id), 'free again after the reply')

    def test_calls_under_way_during_the_upgrade_stay_charged(self):
        migration = importlib.import_module('assistant.migrations.0006_stage12e_reservation_begun')
        now = timezone.now()
        common = {'kind': UsageEvent.KIND_TURN, 'reserved_tokens': 1, 'reserved_usd': 1, 'expires_at': now}
        running = UsageReservation.objects.create(**common)
        done = UsageReservation.objects.create(state=UsageReservation.STATE_SETTLED, **common)

        migration.calls_under_way_have_begun(apps, SimpleNamespace(connection=connection))

        running.refresh_from_db()
        done.refresh_from_db()
        self.assertEqual((running.begun_at, done.begun_at), (running.created_at, None))


class LogTextTests(AssistantCase):

    async def test_the_log_does_not_repeat_questions_or_answers(self):
        question, answer = 'Which seat is mine, row Q?', 'Row Q is behind the dugout.'

        async def quoting(messages, info):
            raise ModelHTTPError(400, 'fake-model', body={'message': f'could not read: {question}'})
            yield ''  # pragma: no cover - makes this an async generator

        with captured_logs() as lines:
            with agent.override(model=text_model(answer)):
                self.assertEqual((await read_stream(await self.ask(question)))[-1][0], 'done')
            with agent.override(model=FunctionModel(stream_function=quoting)):
                self.assertEqual((await read_stream(await self.ask(question)))[-1][0], 'error')
            response = await self.post(
                reverse('assistant:handoff', args=[self.conversation.id]), json.dumps({'reason': question}))
            self.assertLess(response.status_code, 300)

        written = '\n'.join(lines)
        self.assertIn('ModelHTTPError 400 at ', written)
        self.assertIn('assistant.handoff', written)
        for text in (question, answer):
            self.assertNotIn(text, written)


class BoundedApiTests(AssistantCase):

    async def test_unused_conversations_are_used_again(self):
        await self.async_client.aforce_login(self.reader)
        url = reverse('assistant:conversations')
        await Conversation.objects.acreate(user=await sync_to_async(User.objects.create_user)('someone-else'))

        again = await self.async_client.post(url)
        self.assertEqual((again.status_code, json.loads(again.content)['id']), (200, str(self.conversation.id)))

        await Message.objects.acreate(conversation=self.conversation, role='user', content='hi')
        fresh = await self.async_client.post(url)
        self.assertEqual(fresh.status_code, 201)
        self.assertNotEqual(json.loads(fresh.content)['id'], str(self.conversation.id))
        self.assertEqual(await Conversation.objects.filter(user=self.reader).acount(), 2)

    async def test_the_newest_messages_in_order(self):
        for n in range(5):
            await Message.objects.acreate(conversation=self.conversation, role='user', content=f'm{n}')
        await self.async_client.aforce_login(self.reader)
        with mock.patch('assistant.views.MESSAGE_LIST_LIMIT', 3):
            response = await self.async_client.get(reverse('assistant:messages', args=[self.conversation.id]))
        self.assertEqual([m['text'] for m in json.loads(response.content)['messages']], ['m2', 'm3', 'm4'])

    async def test_hostile_json_is_a_bad_request(self):
        await self.async_client.aforce_login(self.reader)
        reply = await Message.objects.acreate(conversation=self.conversation, role='assistant', content='x')
        paths = (reverse('assistant:messages', args=[self.conversation.id]),
                 reverse('assistant:handoff', args=[self.conversation.id]),
                 reverse('assistant:feedback', args=[reply.id]))
        for path in paths:
            for body in ('[' * 100_000, '{"a":' * 50_000, '{"message": ' + '1' * 5000 + '}', b'\xff\xfe', '[]', '"x"'):
                with self.subTest(path=path, body=body[:12]):
                    self.assertEqual((await self.post(path, body)).status_code, 400)
