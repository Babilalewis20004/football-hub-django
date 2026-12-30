"""
W1-B-R1 tests: recovery-token confidentiality (log redaction, link exchange,
response headers) and safe failure of account email configuration.

All tokens are synthetic (secrets.token_urlsafe) and every account is a test
account. The deployed nginx / Daphne / Django logs are checked end to end by
the runtime stack (security-private/w1b/r1); these tests pin the behaviour of
the code those logs depend on.
"""
import io
import logging
import secrets

from django.contrib.auth import get_user_model
from django.core.checks import run_checks
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from config.daphne_server import RedactingAccessLogGenerator
from config.log_redaction import MASK, RedactingFilter, redact

from .headers import NO_STORE

User = get_user_model()


def token():
    return secrets.token_urlsafe(32)


class RedactTests(SimpleTestCase):
    def test_every_token_bearing_path_is_masked(self):
        t = token()
        for path, kept in (
            (f"/password-reset/confirm/MQ/{t}/", "/password-reset/confirm/MQ/"),
            (f"/users/recovery-address/verify/{t}/", "/users/recovery-address/verify/"),
            (f"/users/recovery-address/approve/{t}/", "/users/recovery-address/approve/"),
            (f"/users/2fa/enroll/{t}/", "/users/2fa/enroll/"),
        ):
            with self.subTest(path=kept):
                line = f'GET {path} HTTP/1.1" 302 0'
                cleaned = redact(line)
                self.assertNotIn(t, cleaned)
                self.assertIn(kept + MASK, cleaned)
                self.assertTrue(cleaned.endswith('HTTP/1.1" 302 0'))

    def test_clean_urls_are_left_alone(self):
        for path in ("/password-reset/confirm/MQ/set-password/", "/users/2fa/enroll/confirm/",
                     "/users/recovery-address/approve/", "/users/recovery-address/confirm/",
                     "/users/profile/", "/password-reset/"):
            with self.subTest(path=path):
                self.assertEqual(redact(f"GET {path}"), f"GET {path}")

    def test_url_encoded_paths_in_query_strings_are_masked(self):
        t = token()
        line = f"GET /users/login/?next=%2Fusers%2Frecovery-address%2Fverify%2F{t}%2F"
        self.assertNotIn(t, redact(line))
        line = f"GET /users/login/?next=%2fpassword-reset%2fconfirm%2fMQ%2f{t}%2f"
        self.assertNotIn(t, redact(line))

    def test_secret_query_parameters_are_masked(self):
        t = token()
        for name in ("token", "code", "enrollment_code", "password", "otp", "key", "secret", "TOKEN"):
            with self.subTest(name=name):
                cleaned = redact(f"GET /x/?page=2&{name}={t}&sort=asc")
                self.assertNotIn(t, cleaned)
                self.assertIn("page=2", cleaned)
                self.assertIn("sort=asc", cleaned)

    def test_non_strings_pass_through(self):
        self.assertIsNone(redact(None))
        self.assertEqual(redact(""), "")


class RedactingFilterTests(SimpleTestCase):
    def make_logger(self):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.addFilter(RedactingFilter())
        handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        logger = logging.getLogger(f"w1b-r1-test-{secrets.token_hex(4)}")
        logger.propagate = False
        logger.addHandler(handler)
        return logger, stream

    def test_message_arguments_and_tracebacks_are_masked(self):
        logger, stream = self.make_logger()
        t = token()
        logger.warning("Not Found: %s", f"/users/recovery-address/verify/{t}/")
        try:
            raise ValueError(f"bad /users/2fa/enroll/{t}/")
        except ValueError:
            logger.exception("Internal Server Error: %s", f"/password-reset/confirm/MQ/{t}/")
        output = stream.getvalue()
        self.assertNotIn(t, output)
        self.assertIn("Not Found: /users/recovery-address/verify/" + MASK, output)
        self.assertIn("ValueError", output)  # the traceback is still there

    def test_records_are_never_dropped(self):
        logger, stream = self.make_logger()
        logger.warning("plain message %s", 42)
        self.assertIn("plain message 42", stream.getvalue())
        broken = logging.LogRecord("x", logging.ERROR, __file__, 1, "broken %s %s", ("one",), None)
        self.assertTrue(RedactingFilter().filter(broken))  # malformed: passed on unchanged

    def test_every_configured_handler_redacts(self):
        from django.conf import settings
        handlers = settings.LOGGING["handlers"]
        for name, config in handlers.items():
            if config.get("class", "").endswith("NullHandler"):
                continue
            with self.subTest(handler=name):
                self.assertIn("redact_tokens", config.get("filters", []))


class DaphneAccessLogTests(SimpleTestCase):
    def test_access_log_masks_tokens_and_keeps_the_rest(self):
        stream = io.StringIO()
        generator = RedactingAccessLogGenerator(stream)
        t = token()
        generator("http", "complete", {"method": "GET", "path": f"/password-reset/confirm/MQ/{t}/",
                                       "status": 302, "size": 0, "client": "172.20.0.5:51234"})
        generator("websocket", "connecting", {"path": "/ws/chat/1/", "client": "172.20.0.5:51235"})
        output = stream.getvalue()
        self.assertNotIn(t, output)
        self.assertIn('"GET /password-reset/confirm/MQ/' + MASK + '/" 302', output)
        self.assertIn('"WSCONNECTING /ws/chat/1/"', output)
        self.assertIn("172.20.0.5", output)

    def test_launcher_installs_the_redacting_generator(self):
        from unittest import mock

        from daphne import cli

        from config import daphne_server
        original = cli.AccessLogGenerator
        try:
            with mock.patch.object(cli.CommandLineInterface, "entrypoint", return_value=None) as entry:
                daphne_server.main()
            entry.assert_called_once()
            self.assertIs(cli.AccessLogGenerator, RedactingAccessLogGenerator)
        finally:
            cli.AccessLogGenerator = original


class EmailBackendCheckTests(SimpleTestCase):
    def errors(self):
        return [m for m in run_checks() if m.id == "users.E001"]

    @override_settings(DEBUG=False, EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend")
    def test_console_backend_is_refused_in_production(self):
        self.assertEqual(len(self.errors()), 1)

    @override_settings(DEBUG=False, EMAIL_BACKEND="django.core.mail.backends.filebased.EmailBackend")
    def test_file_backend_is_refused_in_production(self):
        self.assertEqual(len(self.errors()), 1)

    @override_settings(DEBUG=True, EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend")
    def test_console_backend_is_allowed_for_local_development(self):
        self.assertEqual(self.errors(), [])

    @override_settings(DEBUG=False, EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend")
    def test_smtp_backend_is_accepted(self):
        self.assertEqual(self.errors(), [])


SMTP = "django.core.mail.backends.smtp.EmailBackend"


class SmtpCredentialCheckTests(SimpleTestCase):
    def warnings(self):
        return [m for m in run_checks(include_deployment_checks=True) if m.id == "users.W004"]

    @override_settings(EMAIL_BACKEND=SMTP, EMAIL_HOST_USER="mailer", EMAIL_USE_TLS=False, EMAIL_USE_SSL=False)
    def test_credentials_without_tls_are_flagged(self):
        self.assertEqual(len(self.warnings()), 1)

    @override_settings(EMAIL_BACKEND=SMTP, EMAIL_HOST_USER="mailer", EMAIL_USE_TLS=True)
    def test_credentials_over_tls_are_accepted(self):
        self.assertEqual(self.warnings(), [])

    @override_settings(EMAIL_BACKEND=SMTP, EMAIL_HOST_USER="", EMAIL_USE_TLS=False)
    def test_an_unauthenticated_relay_is_not_flagged(self):
        self.assertEqual(self.warnings(), [])


@override_settings(ACCOUNT_EMAIL_ORIGIN="https://hub.example.test")
class LinkExchangeTests(TestCase):
    """Every emailed link moves its token into the session and redirects to a
    clean URL - signed in or not, gated or not - so the token never reaches
    ?next=, a Referer or a later request line."""

    LINKS = (
        ("password_reset_confirm", {"uidb64": "MQ"}, None),
        ("recovery_address_verify", {}, "recovery_address_confirm"),
        ("recovery_address_approve_link", {}, "recovery_address_approve"),
        ("two_factor_enroll_link", {}, "two_factor_enroll_confirm"),
    )

    def link(self, name, kwargs, t):
        return reverse(name, kwargs={**kwargs, "token": t})

    def check_clean(self, client):
        for name, kwargs, clean in self.LINKS:
            t = token()
            with self.subTest(link=name):
                response = client.get(self.link(name, kwargs, t))
                self.assertEqual(response.status_code, 302 if clean else response.status_code)
                location = response.get("Location", "")
                self.assertNotIn(t, location)
                if clean:
                    self.assertEqual(location, reverse(clean))
                self.assertEqual(response["Referrer-Policy"], "strict-origin")
                self.assertEqual(response["Cache-Control"], NO_STORE)

    def test_signed_out(self):
        self.check_clean(Client())

    def test_signed_in_reader(self):
        client = Client()
        client.force_login(User.objects.create_user("w1b-r1-reader", "r@example.test", token()))
        self.check_clean(client)

    def test_signed_in_privileged_user_owing_enrollment(self):
        """The 2FA gate would redirect to setup with ?next=<the link>."""
        client = Client()
        client.force_login(User.objects.create_user("w1b-r1-editor", "e@example.test", token(), role="editor"))
        self.check_clean(client)
        # ...while an ordinary page is still gated.
        self.assertTrue(client.get(reverse("profile"))["Location"].startswith(reverse("two_factor_setup")))

    def test_clean_pages_are_not_stored_and_send_no_referrer(self):
        client = Client()
        client.force_login(User.objects.create_user("w1b-r1-pages", "p@example.test", token()))
        for name in ("profile", "recovery_address_confirm", "recovery_address_approve",
                     "two_factor_enroll_confirm", "two_factor_setup", "password_reset",
                     "password_reset_done", "password_reset_complete"):
            with self.subTest(page=name):
                response = client.get(reverse(name))
                self.assertEqual(response["Cache-Control"], NO_STORE, name)
                self.assertEqual(response["Referrer-Policy"], "strict-origin", name)
