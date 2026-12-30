"""Phase 4: handing an assistant conversation to the human support team."""
import json
from unittest import mock

from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django_otp import DEVICE_ID_SESSION_KEY
from django_otp.plugins.otp_totp.models import TOTPDevice
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel

from assistant.agent import agent
from assistant.models import Conversation, Message
from chat.models import ChatMessage, ChatSession
from chat.socket_testing import anonymous_session, connect, logged_in_session
from chat.permissions import claim_session
from chat.services import DEFAULT_HANDOFF_MESSAGE, HANDOFF_REASON_MAX, PREVIEW_CHARS, create_handoff

from .agent_helpers import ENABLED, read_stream, reset_cache, tool_returns

User = get_user_model()


def make_user(username, **extra):
    return User.objects.create_user(username=username, email=f'{username}@test.com', password='Password123!', **extra)


def handoff_model(reason, answer):
    """Calls request_human_handoff, then streams `answer`."""
    async def stream(messages, info: AgentInfo):
        if not tool_returns(messages):
            yield {0: DeltaToolCall(
                name='request_human_handoff', json_args=json.dumps({'reason': reason}), tool_call_id='h1',
            )}
        else:
            yield answer
    return FunctionModel(stream_function=stream)


class CreateHandoffTests(TestCase):
    def setUp(self):
        self.reader = make_user('reader', first_name='Rae', last_name='Reader')
        self.conversation = Conversation.objects.create(user=self.reader, title='Ticket question')

    def test_creates_a_linked_support_chat_and_escalates(self):
        with mock.patch('chat.services.notify_support') as notify, \
                self.captureOnCommitCallbacks(execute=True):
            session, created = create_handoff(self.conversation, reason='  My   account\nis locked ')

        self.assertTrue(created)
        self.assertEqual(session.conversation, self.conversation)
        self.assertEqual(session.visitor, self.reader)
        self.assertEqual(session.visitor_name, 'Rae Reader')
        self.assertEqual(session.status, 'open')
        first = session.messages.get()
        self.assertEqual(first.body, 'My account is locked')
        self.assertFalse(first.is_staff_message)
        self.conversation.refresh_from_db()
        self.assertEqual(self.conversation.status, Conversation.STATUS_ESCALATED)

        sent = [call.args[0] for call in notify.call_args_list]
        self.assertEqual([p['type'] for p in sent], ['handoff.requested', 'unread.count'])
        self.assertEqual(sent[0]['session_id'], session.id)
        self.assertEqual(sent[0]['reason'], 'My account is locked')
        # Each inbox counts for itself what its agent may see.
        self.assertNotIn('count', sent[1])

    def test_the_inbox_hears_only_the_beginning_of_the_reason(self):
        with mock.patch('chat.services.notify_support') as notify, \
                self.captureOnCommitCallbacks(execute=True):
            session, _ = create_handoff(self.conversation, reason='long ' * 60)

        self.assertEqual(notify.call_args_list[0].args[0]['reason'], ('long ' * 60)[:PREVIEW_CHARS])
        self.assertGreater(len(session.messages.get().body), PREVIEW_CHARS)

    def test_a_character_the_database_cannot_store_is_dropped(self):
        session, _ = create_handoff(self.conversation, reason='locked\x00 out')
        self.assertEqual(session.messages.get().body, 'locked out')

    def test_a_username_may_be_longer_than_a_chat_keeps(self):
        reader = make_user('u' * 150)
        session, _ = create_handoff(Conversation.objects.create(user=reader))
        self.assertEqual((session.visitor_name, session.messages.get().sender_name), ('u' * 100, 'u' * 100))

    def test_is_idempotent_while_open(self):
        first, _ = create_handoff(self.conversation)
        again, created = create_handoff(self.conversation, reason='second try')

        self.assertFalse(created)
        self.assertEqual(again.pk, first.pk)
        self.assertEqual(ChatSession.objects.count(), 1)
        self.assertEqual(ChatMessage.objects.count(), 1)

    def test_reason_defaults_and_is_capped(self):
        session, _ = create_handoff(self.conversation, reason='   ')
        self.assertEqual(session.messages.get().body, DEFAULT_HANDOFF_MESSAGE)

        other = Conversation.objects.create(user=self.reader)
        session, _ = create_handoff(other, reason='x' * 2000)
        self.assertEqual(len(session.messages.get().body), HANDOFF_REASON_MAX)

    def test_closing_the_chat_returns_the_visitor_to_the_assistant(self):
        session, _ = create_handoff(self.conversation)
        self.client.force_login(self.reader)

        response = self.client.post(reverse('chat_close', args=[session.id]))

        self.assertEqual(response.status_code, 200)
        self.conversation.refresh_from_db()
        self.assertEqual(self.conversation.status, Conversation.STATUS_ACTIVE)

        # A new handoff starts a fresh chat.
        second, created = create_handoff(self.conversation)
        self.assertTrue(created)
        self.assertNotEqual(second.pk, session.pk)


class HandoffApiTests(TestCase):
    def setUp(self):
        reset_cache()
        self.reader = make_user('reader')
        self.other = make_user('other')

    def handoff_url(self, conversation):
        return reverse('assistant:handoff', args=[conversation.id])

    async def post_handoff(self, conversation, body=None):
        return await self.async_client.post(
            self.handoff_url(conversation), data=json.dumps(body or {}), content_type='application/json',
        )

    async def test_hidden_while_disabled(self):
        conversation = await Conversation.objects.acreate(user=self.reader)
        await self.async_client.aforce_login(self.reader)

        self.assertEqual((await self.post_handoff(conversation)).status_code, 404)

    @ENABLED
    async def test_anonymous_gets_401(self):
        conversation = await Conversation.objects.acreate(user=self.reader)

        self.assertEqual((await self.post_handoff(conversation)).status_code, 401)

    @ENABLED
    async def test_talk_to_a_person(self):
        conversation = await Conversation.objects.acreate(user=self.reader)
        await self.async_client.aforce_login(self.reader)

        response = await self.post_handoff(conversation, {'reason': 'Billing question'})

        self.assertEqual(response.status_code, 201)
        data = json.loads(response.content)
        session = await ChatSession.objects.aget(pk=data['session_id'])
        self.assertEqual(session.conversation_id, conversation.id)
        self.assertEqual(data['messages_url'], reverse('chat_messages', args=[session.id]))
        self.assertEqual(data['socket_path'], f'/ws/chat/{session.id}/')

        # Repeating it returns the same open chat.
        again = await self.post_handoff(conversation)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(json.loads(again.content)['session_id'], session.id)

        # History reports the open handoff, and the assistant stands aside.
        history = json.loads((await self.async_client.get(
            reverse('assistant:messages', args=[conversation.id]))).content)
        self.assertEqual(history['conversation']['status'], 'escalated')
        self.assertEqual(history['handoff']['session_id'], session.id)
        turn = await self.async_client.post(
            reverse('assistant:messages', args=[conversation.id]),
            data=json.dumps({'message': 'hello?'}), content_type='application/json',
        )
        self.assertEqual(turn.status_code, 409)

    @ENABLED
    async def test_no_handoff_field_without_one(self):
        conversation = await Conversation.objects.acreate(user=self.reader)
        await self.async_client.aforce_login(self.reader)

        history = json.loads((await self.async_client.get(
            reverse('assistant:messages', args=[conversation.id]))).content)

        self.assertIsNone(history['handoff'])

    @ENABLED
    async def test_cannot_hand_off_someone_elses_conversation(self):
        conversation = await Conversation.objects.acreate(user=self.other)
        await self.async_client.aforce_login(self.reader)

        self.assertEqual((await self.post_handoff(conversation)).status_code, 404)
        self.assertFalse(await ChatSession.objects.aexists())

    @ENABLED
    async def test_reason_must_be_text(self):
        conversation = await Conversation.objects.acreate(user=self.reader)
        await self.async_client.aforce_login(self.reader)

        response = await self.post_handoff(conversation, {'reason': ['x']})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.content)['error'], 'invalid_reason')

    @ENABLED
    @override_settings(ASSISTANT_RATE_LIMIT_PER_MINUTE=1)
    async def test_handoffs_are_rate_limited(self):
        first = await Conversation.objects.acreate(user=self.reader)
        second = await Conversation.objects.acreate(user=self.reader)
        await self.async_client.aforce_login(self.reader)

        self.assertEqual((await self.post_handoff(first)).status_code, 201)
        response = await self.post_handoff(second)

        self.assertEqual(response.status_code, 429)
        self.assertIn('Retry-After', response)

    @ENABLED
    async def test_agent_can_only_offer_a_handoff(self):
        # Consolidated brief G (TM-16): the tool used to open the support
        # chat itself, so injected article text could page every agent.
        # It now only offers; the reader confirms through the endpoint.
        conversation = await Conversation.objects.acreate(user=self.reader)
        await self.async_client.aforce_login(self.reader)

        model = handoff_model('Wants to change their email', "Press Talk to a person to reach our team.")
        with agent.override(model=model):
            response = await self.async_client.post(
                reverse('assistant:messages', args=[conversation.id]),
                data=json.dumps({'message': 'Can I talk to a person about my account?'}),
                content_type='application/json',
            )
            events = await read_stream(response)

        names = [name for name, _ in events]
        self.assertEqual(names[0], 'meta')
        self.assertIn('tool', names)
        self.assertNotIn('handoff', names)
        self.assertLess(names.index('handoff_offer'), names.index('done'))
        self.assertEqual(dict(events)['tool']['label'], 'Offering to connect you to our team…')
        self.assertEqual(dict(events)['handoff_offer']['confirm_url'], self.handoff_url(conversation))

        # Nothing was created or escalated by the model.
        self.assertFalse(await ChatSession.objects.filter(conversation=conversation).aexists())
        await conversation.arefresh_from_db()
        self.assertEqual(conversation.status, Conversation.STATUS_ACTIVE)

        # The reader's confirmation opens it, without the model's reason.
        confirmed = await self.post_handoff(conversation)
        self.assertEqual(confirmed.status_code, 201)
        session = await ChatSession.objects.aget(conversation=conversation)
        self.assertEqual((await session.messages.aget()).body, DEFAULT_HANDOFF_MESSAGE)

    @ENABLED
    @override_settings(ASSISTANT_HANDOFFS_PER_DAY=2, ASSISTANT_RATE_LIMIT_PER_MINUTE=100)
    async def test_daily_handoff_cap(self):
        await self.async_client.aforce_login(self.reader)
        conversations = [await Conversation.objects.acreate(user=self.reader) for _ in range(3)]

        self.assertEqual((await self.post_handoff(conversations[0])).status_code, 201)
        # Re-confirming an open handoff is idempotent and not counted.
        self.assertEqual((await self.post_handoff(conversations[0])).status_code, 200)
        self.assertEqual((await self.post_handoff(conversations[1])).status_code, 201)
        refused = await self.post_handoff(conversations[2])

        self.assertEqual((refused.status_code, json.loads(refused.content)['error']), (429, 'handoff_limit'))
        self.assertIn('Retry-After', refused)
        self.assertEqual(await ChatSession.objects.filter(visitor=self.reader).acount(), 2)


class SupportViewsTests(TestCase):
    def setUp(self):
        self.reader = make_user('reader')
        self.agent = make_user('agent', role='editor')
        device = TOTPDevice.objects.create(user=self.agent, name='test-device', confirmed=True)
        self.client.force_login(self.agent)
        session = self.client.session
        session[DEVICE_ID_SESSION_KEY] = device.persistent_id
        session.save()

        self.conversation = Conversation.objects.create(user=self.reader)
        Message.objects.create(conversation=self.conversation, role=Message.ROLE_USER,
                               content='Why is my comment hidden?')
        Message.objects.create(conversation=self.conversation, role=Message.ROLE_ASSISTANT,
                               status=Message.STATUS_COMPLETE,
                               content='Comments are moderated. <script>alert(1)</script>')
        self.session, _ = create_handoff(self.conversation, reason='Comment hidden')
        claim_session(self.session.pk, self.agent)

    def test_transcript_is_not_shown_before_the_chat_is_claimed(self):
        ChatSession.objects.filter(pk=self.session.pk).update(agent=None)

        response = self.client.get(reverse('support_chat_room', args=[self.session.id]))

        self.assertContains(response, 'Claim chat')
        self.assertContains(response, 'Comment hidden')  # the preview
        self.assertNotContains(response, 'Why is my comment hidden?')
        self.assertNotContains(response, 'support-room-transcript')

    def test_room_shows_the_assistant_transcript_escaped(self):
        response = self.client.get(reverse('support_chat_room', args=[self.session.id]))

        self.assertContains(response, 'id="support-room-transcript"')
        self.assertContains(response, 'Why is my comment hidden?')
        self.assertContains(response, 'Comments are moderated. &lt;script&gt;alert(1)&lt;/script&gt;')
        self.assertNotContains(response, '<script>alert(1)</script>')
        self.assertContains(response, 'From the assistant')

    def test_room_does_not_render_chat_messages_as_site_alerts(self):
        # The room used to pass its chat history as `messages`, which
        # base.html renders as django.contrib.messages alert banners.
        response = self.client.get(reverse('support_chat_room', args=[self.session.id]))

        self.assertContains(response, 'Comment hidden', count=1)
        self.assertNotContains(response, 'alert-dismissible')

    def test_room_for_a_legacy_chat_has_no_transcript(self):
        # from the retired widget
        legacy = ChatSession.objects.create(visitor_name='Visitor', agent=self.agent)

        response = self.client.get(reverse('support_chat_room', args=[legacy.id]))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'id="support-room-transcript"')

    def test_inbox_marks_handoffs(self):
        response = self.client.get(reverse('support_inbox'))

        self.assertContains(response, 'From the assistant', count=1)


class HandoffSocketTests(TransactionTestCase):
    """The human leg runs over the existing Channels consumers."""

    def setUp(self):
        self.reader = make_user('reader')
        self.other = make_user('other')
        self.agent = make_user('agent', role='editor')
        self.agent_device = TOTPDevice.objects.create(user=self.agent, name='test-device', confirmed=True)
        self.conversation = Conversation.objects.create(user=self.reader)

        self.reader_session = logged_in_session(self.reader)
        self.other_session = logged_in_session(self.other)
        self.agent_session = logged_in_session(self.agent, otp_device=self.agent_device)

    async def test_support_inbox_hears_about_a_handoff(self):
        inbox, connected = await connect('/ws/chat/support/', self.agent_session)
        self.assertTrue(connected)
        self.assertEqual((await inbox.receive_json_from())['type'], 'unread.count')

        session, _ = await sync_to_async(create_handoff)(self.conversation, reason='Need a hand')

        event = await inbox.receive_json_from()
        self.assertEqual(event['type'], 'handoff.requested')
        self.assertEqual(event['session_id'], session.id)
        self.assertEqual(event['reason'], 'Need a hand')
        self.assertEqual((await inbox.receive_json_from())['type'], 'unread.count')
        await inbox.disconnect()

    async def test_only_the_visitor_and_staff_join_the_handoff_chat(self):
        session, _ = await sync_to_async(create_handoff)(self.conversation)
        path = f'/ws/chat/{session.id}/'

        for intruder in (self.other_session, anonymous_session()):
            communicator, connected = await connect(path, intruder)
            self.assertFalse(connected, intruder)

        visitor, connected = await connect(path, self.reader_session)
        self.assertTrue(connected)
        await sync_to_async(claim_session)(session.pk, self.agent)
        staff, connected = await connect(path, self.agent_session)
        self.assertTrue(connected)

        await staff.send_json_to({'message': 'Hi, I can help.'})
        for communicator, name in ((visitor, 'Football Hub team'), (staff, 'agent')):
            received = await communicator.receive_json_from()
            self.assertEqual(received['message'], 'Hi, I can help.')
            self.assertTrue(received['is_staff_message'])
            # The visitor learns that the team answered, not which account.
            self.assertEqual(received['sender_name'], name)
            self.assertNotIn('agent_id', received)

        await visitor.send_json_to({'message': 'Thanks!', 'sender_name': 'Spoofed'})
        received = await staff.receive_json_from()
        self.assertEqual(received['sender_name'], 'reader')
        self.assertFalse(received['is_staff_message'])

        await visitor.disconnect()
        await staff.disconnect()
