from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.test import TestCase, Client, override_settings
from django.urls import reverse

from core import ratelimit

from .models import Feedback, Subscriber

User = get_user_model()


def _reset_form_limits():
    # The per-IP counters live in the shared cache, which outlives a test's
    # database transaction; every test starts from zero.
    for scope in ("feedback", "subscribe"):
        ratelimit.reset(scope, "127.0.0.1", window=3600)


class StaticPageViewTests(TestCase):

    def setUp(self):
        self.client = Client()

    def test_static_pages_return_200(self):
        urls = [
            "privacy_policy",
            "terms_of_use",
            "about_us",
            "cookies",
            "careers",
            "contact_us",
        ]
        for name in urls:
            with self.subTest(name=name):
                response = self.client.get(reverse(name))
                self.assertEqual(response.status_code, 200)


class FeedbackViewTests(TestCase):

    def setUp(self):
        _reset_form_limits()
        self.addCleanup(_reset_form_limits)
        self.client = Client()
        self.user = User.objects.create_user(
            username="reader",
            email="reader@test.com",
            password="Password123!",
        )

    def test_get_renders_empty_form(self):
        response = self.client.get(reverse("feedback"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("form", response.context)

    def test_anonymous_valid_submission_creates_feedback(self):
        response = self.client.post(
            reverse("feedback"),
            {
                "rating": 5,
                "name": "Jane Doe",
                "email": "jane@example.com",
                "comment": "Loved the coverage!",
            },
        )
        self.assertRedirects(response, reverse("feedback"))
        self.assertTrue(
            Feedback.objects.filter(email="jane@example.com", rating=5).exists()
        )
        feedback = Feedback.objects.get(email="jane@example.com")
        self.assertIsNone(feedback.user)

    def test_authenticated_submission_fills_in_user_defaults(self):
        self.client.login(username="reader", password="Password123!")
        response = self.client.post(
            reverse("feedback"),
            {
                "rating": 4,
                "name": "",
                "email": "",
                "comment": "Pretty good site.",
            },
        )
        self.assertRedirects(response, reverse("feedback"))
        feedback = Feedback.objects.get(comment="Pretty good site.")
        self.assertEqual(feedback.user, self.user)
        self.assertEqual(feedback.name, self.user.username)
        self.assertEqual(feedback.email, self.user.email)

    def test_invalid_submission_does_not_create_feedback(self):
        response = self.client.post(reverse("feedback"), {"rating": "", "comment": ""})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Feedback.objects.exists())


class SubscribeViewTests(TestCase):

    def setUp(self):
        _reset_form_limits()
        self.addCleanup(_reset_form_limits)
        self.client = Client()

    def test_get_not_allowed(self):
        response = self.client.get(reverse("subscribe"))
        self.assertEqual(response.status_code, 405)

    def test_valid_email_creates_subscriber_and_redirects_home(self):
        response = self.client.post(reverse("subscribe"), {"email": "fan@example.com"})
        self.assertRedirects(response, reverse("home"))
        self.assertTrue(Subscriber.objects.filter(email="fan@example.com").exists())

    def test_duplicate_email_does_not_create_second_subscriber(self):
        Subscriber.objects.create(email="fan@example.com")
        self.client.post(reverse("subscribe"), {"email": "fan@example.com"})
        self.assertEqual(Subscriber.objects.filter(email="fan@example.com").count(), 1)

    def test_invalid_email_redirects_home_without_creating(self):
        response = self.client.post(reverse("subscribe"), {"email": "not-an-email"})
        self.assertRedirects(response, reverse("home"))
        self.assertFalse(Subscriber.objects.exists())

    def test_next_param_redirects_to_safe_url(self):
        response = self.client.post(
            reverse("subscribe"),
            {"email": "fan2@example.com", "next": reverse("about_us")},
        )
        self.assertRedirects(response, reverse("about_us"))

    def test_next_param_ignores_unsafe_external_url(self):
        response = self.client.post(
            reverse("subscribe"),
            {"email": "fan3@example.com", "next": "https://evil.example.com/"},
        )
        self.assertRedirects(response, reverse("home"))

    def test_next_param_that_is_no_address_is_ignored(self):
        response = self.client.post(reverse("subscribe"), {"email": "fan4@example.com", "next": "no-address"})
        self.assertRedirects(response, reverse("home"))


class SubscribeEnumerationAndLimitTests(TestCase):
    """Consolidated brief C: the newsletter form does not reveal whether an
    address is subscribed, and is rate limited per source address."""

    def setUp(self):
        _reset_form_limits()
        self.addCleanup(_reset_form_limits)

    def _message(self, email):
        # A fresh client per submission: an undisplayed message from an
        # earlier request would otherwise be carried over in the cookie.
        response = self.client_class().post(reverse("subscribe"), {"email": email})
        return [str(m) for m in get_messages(response.wsgi_request)]

    def test_same_message_for_new_and_existing_addresses(self):
        Subscriber.objects.create(email="known@example.com")
        self.assertEqual(self._message("known@example.com"), self._message("new@example.com"))

    @override_settings(SUBSCRIBE_RATE_LIMIT_PER_HOUR=2)
    def test_subscribe_is_rate_limited_per_source(self):
        for n in range(2):
            self.client.post(reverse("subscribe"), {"email": f"fan{n}@example.com"})
        self.client.post(reverse("subscribe"), {"email": "fan-extra@example.com"})
        self.assertEqual(Subscriber.objects.count(), 2)
        self.assertFalse(Subscriber.objects.filter(email="fan-extra@example.com").exists())

    @override_settings(FEEDBACK_RATE_LIMIT_PER_HOUR=1)
    def test_feedback_is_rate_limited_per_source(self):
        data = {"rating": 5, "name": "Fan", "email": "fan@example.com", "comment": "Great site, thanks for the coverage."}
        self.client.post(reverse("feedback"), data)
        response = self.client.post(reverse("feedback"), data)
        self.assertEqual(response.status_code, 429)
