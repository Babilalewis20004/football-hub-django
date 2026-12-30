"""Whether and how base.html renders the assistant widget (rollout switch).

Since Phase 6 there is no fallback: the human-only chat widget is gone and
people outside the rollout see no chat widget at all."""
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django_otp import DEVICE_ID_SESSION_KEY
from django_otp.plugins.otp_totp.models import TOTPDevice

from .agent_helpers import ENABLED

User = get_user_model()

ASSISTANT_JS = 'js/assistant_widget.js'
LEGACY_JS = 'js/chat_widget.js'  # retired in Phase 6; must never come back


def make_user(username, **extra):
    return User.objects.create_user(username=username, email=f'{username}@test.com', password='Password123!', **extra)


class WidgetSelectionTests(TestCase):
    def setUp(self):
        self.reader = make_user('reader')

    def home(self):
        response = self.client.get(reverse('home'))
        self.assertEqual(response.status_code, 200)
        return response

    def assertNoWidget(self, response):
        self.assertNotContains(response, 'id="chat-widget"')
        self.assertNotContains(response, ASSISTANT_JS)
        self.assertNotContains(response, LEGACY_JS)

    def assertAssistantWidget(self, response, mode):
        self.assertContains(response, ASSISTANT_JS)
        self.assertNotContains(response, LEGACY_JS)
        self.assertContains(response, f'data-mode="{mode}"')

    def test_feature_off_shows_no_widget(self):
        self.assertNoWidget(self.home())

        self.client.force_login(self.reader)
        self.assertNoWidget(self.home())

    @ENABLED
    @override_settings(ASSISTANT_STAFF_ONLY=True)
    def test_staff_only_rollout(self):
        self.assertNoWidget(self.home())  # anonymous

        self.client.force_login(self.reader)
        self.assertNoWidget(self.home())

        # Staff accounts must use 2FA (W1-B), so the staff session is OTP-verified.
        staffer = make_user('staffer', is_staff=True)
        device = TOTPDevice.objects.create(user=staffer, name='test-device', confirmed=True)
        self.client.force_login(staffer)
        session = self.client.session
        session[DEVICE_ID_SESSION_KEY] = device.persistent_id
        session.save()
        self.assertAssistantWidget(self.home(), 'assistant')

    @ENABLED
    def test_full_rollout_gives_readers_the_assistant(self):
        self.client.force_login(self.reader)
        response = self.home()

        self.assertAssistantWidget(response, 'assistant')
        self.assertContains(response, f'data-conversations-url="{reverse("assistant:conversations")}"')
        self.assertContains(response, f'data-feedback-url="{reverse("assistant:feedback", args=[0])}"')
        self.assertContains(response, f'data-user-id="{self.reader.pk}"')
        self.assertContains(response, 'id="assistant-input"')
        self.assertContains(response, 'maxlength="2000"')

    @ENABLED
    def test_readers_are_told_who_can_read_along_before_they_ask_for_a_person(self):
        # Stage 12-E (OBS-04): the support room shows the team the questions
        # and answers that came before the hand-off.
        self.client.force_login(self.reader)
        response = self.home()

        self.assertContains(response, 'If you talk to a person, our team can read this conversation.')
        self.assertContains(response, 'aria-describedby="assistant-handoff-notice"')

    @ENABLED
    def test_full_rollout_shows_anonymous_visitors_a_login_prompt(self):
        response = self.home()

        self.assertAssistantWidget(response, 'login')
        self.assertContains(response, f'href="{reverse("login")}?next=/"')
        self.assertNotContains(response, 'id="assistant-input"')
        # No conversation endpoints are needed (or usable) logged out.
        self.assertContains(response, 'data-user-id=""')

    @ENABLED
    def test_support_pages_render_no_widget(self):
        # Support agents are editors/admins, so their session must pass 2FA.
        agent = make_user('agent', role='editor')
        device = TOTPDevice.objects.create(user=agent, name='test-device', confirmed=True)
        self.client.force_login(agent)
        session = self.client.session
        session[DEVICE_ID_SESSION_KEY] = device.persistent_id
        session.save()

        response = self.client.get(reverse('support_inbox'))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, ASSISTANT_JS)
        self.assertNotContains(response, LEGACY_JS)
