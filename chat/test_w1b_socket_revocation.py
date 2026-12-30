"""
W1-B: account-recovery and MFA lifecycle changes reach open WebSockets.

Each change below is driven through its real entry point (admin view, reset
view, profile action, management command) and observed only as a client
would see it: the open socket is closed with CLOSE_UNAUTHORISED - at once
through the revocation event, or within the periodic re-check interval when
the event is lost. Uses the W1-A socket harness and the configured channel
layer (in-memory, or Redis with the W0 ACL users when REDIS_URL is set).
"""
import re
import secrets
from io import StringIO
from unittest import mock

from asgiref.sync import sync_to_async
from channels.layers import get_channel_layer
from django.core import mail
from django.core.management import call_command
from django.db import transaction
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone
from django_otp import DEVICE_ID_SESSION_KEY
from django_otp.oath import totp as raw_totp
from django_otp.plugins.otp_totp.models import TOTPDevice

from users import grants
from users.models import AccountSecurityGrant, RecoveryAddress
from users.twofactor import end_sessions, generate_recovery_codes, reset_2fa_for_user

from .consumers import CLOSE_UNAUTHORISED
from .socket_testing import connect, logged_in_session
from .test_w1a_socket_revocation import IMMEDIATE, SocketTestCase, User, next_close, stays_open

ORIGIN = "https://hub.example.test"


def code_for(device):
    token = raw_totp(device.bin_key, device.step, device.t0, device.digits)
    return f"{token:0{device.digits}d}"


def verified_client(user, device):
    client = Client()
    client.force_login(user)
    session = client.session
    session[DEVICE_ID_SESSION_KEY] = device.persistent_id
    session.save()
    return client


class W1BSocketTestCase(SocketTestCase):
    def setUp(self):
        super().setUp()
        self.root_password = secrets.token_urlsafe(18)
        self.root = User.objects.create_superuser("w1b-root", "root@example.test", self.root_password)
        self.root_device = TOTPDevice.objects.create(user=self.root, name="root", confirmed=True)
        generate_recovery_codes(self.agent)

    def admin_reset(self):
        client = verified_client(self.root, self.root_device)
        return client.post(
            reverse("admin:users_customuser_reset_mfa", args=[self.agent.pk]),
            {"reason": "synthetic socket test", "password": self.root_password, "code": code_for(self.root_device)},
        )

    async def assert_closed_now(self, communicator, timeout=IMMEDIATE):
        code, _ = await next_close(communicator, timeout)
        self.assertEqual(code, CLOSE_UNAUTHORISED)


@override_settings(WEBSOCKET_REVALIDATE_SECONDS=30, ACCOUNT_EMAIL_ORIGIN=ORIGIN,
                   PASSWORD_RESET_MIN_RESPONSE_SECONDS=0)
class ImmediateW1BRevocationTests(W1BSocketTestCase):
    async def test_admin_mfa_reset_closes_the_targets_sockets(self):
        inbox, _ = await self.open_agent()
        response = await sync_to_async(self.admin_reset)()
        self.assertEqual(response.status_code, 302)
        await self.assert_closed_now(inbox)

    async def test_completed_password_reset_closes_sockets(self):
        communicator, _ = await self.open_visitor()

        def reset():
            self.visitor.email = "visitor@example.test"
            self.visitor.save()
            # W1-B-R1: reset links go to a verified recovery address only.
            now = timezone.now()
            RecoveryAddress.objects.create(user=self.visitor, email="visitor@example.test",
                                           verified_at=now, usable_after=now)
            client = Client()
            client.post(reverse("password_reset"), {"email": "visitor@example.test"})
            link = re.search(r"https?://\S+/password-reset/confirm/\S+/", mail.outbox[-1].body).group(0)
            response = client.get("/" + link.split("://", 1)[1].split("/", 1)[1], follow=True)
            new = secrets.token_urlsafe(18)
            return client.post(response.redirect_chain[-1][0], {"new_password1": new, "new_password2": new})

        response = await sync_to_async(reset)()
        self.assertEqual(response.status_code, 302)
        await self.assert_closed_now(communicator)

    async def test_disabling_mfa_elsewhere_closes_other_sessions_sockets(self):
        password = secrets.token_urlsafe(18)

        def prepare():
            self.visitor.set_password(password)
            self.visitor.save()
            device = TOTPDevice.objects.create(user=self.visitor, name="v", confirmed=True)
            return device, logged_in_session(self.visitor, otp_device=device)

        device, session = await sync_to_async(prepare)()
        communicator, connected = await connect(self.room, session)
        self.assertTrue(connected)

        def disable():
            return verified_client(self.visitor, device).post(
                reverse("two_factor_disable"), {"password": password, "code": code_for(device)},
            )

        await sync_to_async(disable)()
        await self.assert_closed_now(communicator)

    async def test_recovery_address_confirmation_closes_other_sessions_sockets(self):
        password = secrets.token_urlsafe(18)

        def set_password():
            self.visitor.set_password(password)
            # W1-B-R1: a password-only session may confirm its registration
            # address; any other address needs a second factor or approval.
            self.visitor.email = "v.new@example.test"
            self.visitor.save()

        # Before the socket opens: a password change would itself revoke it.
        await sync_to_async(set_password)()
        communicator, _ = await self.open_visitor()

        def change_address():
            client = Client()
            client.force_login(self.visitor)
            client.post(reverse("recovery_address_change"), {"email": "v.new@example.test", "password": password})
            link = re.search(r"https?://\S+/recovery-address/verify/\S+/", mail.outbox[-1].body).group(0)
            client.get("/" + link.split("://", 1)[1].split("/", 1)[1])
            return client.post(reverse("recovery_address_confirm"))

        self.assertTrue(await stays_open(communicator, 0.3))
        await sync_to_async(change_address)()
        await self.assert_closed_now(communicator)

    async def test_break_glass_closes_sockets(self):
        inbox, _ = await self.open_agent()
        await sync_to_async(call_command)(
            "mfa_enrollment", "break-glass", "--user", self.agent.username,
            "--reason", "synthetic socket test", "--confirm", self.agent.username, stdout=StringIO(),
        )
        await self.assert_closed_now(inbox)

    async def test_rolled_back_reset_revokes_nothing(self):
        inbox, session = await self.open_agent()

        def failing_reset():
            try:
                with transaction.atomic():
                    reset_2fa_for_user(self.agent)
                    end_sessions(self.agent)
                    raise RuntimeError("simulated failure before commit")
            except RuntimeError:
                pass

        await sync_to_async(failing_reset)()
        self.assertTrue(await stays_open(inbox, 1.0))
        self.assertTrue(await TOTPDevice.objects.filter(pk=self.device.pk).aexists())
        await inbox.disconnect()

    async def test_pending_enrollment_session_gets_no_staff_socket(self):
        def pending():
            editor = User.objects.create_user("w1b-pending", password=secrets.token_urlsafe(18), role="editor")
            session = logged_in_session(editor)
            _, token = grants.issue(editor, grants.ENROLL_MFA, AccountSecurityGrant.CHANNEL_OPERATOR,
                                    minutes=grants.enrollment_minutes(), operator="operator:test", reason="test")
            self.assertIsNotNone(grants.redeem_enrollment(editor, token, session.session_key))
            return session

        session = await sync_to_async(pending)()
        communicator, connected = await connect("/ws/chat/support/", session)
        self.assertFalse(connected)


@override_settings(WEBSOCKET_REVALIDATE_SECONDS=1)
class LostEventW1BRevocationTests(W1BSocketTestCase):
    async def test_admin_reset_with_the_channel_layer_down_still_closes_within_the_interval(self):
        inbox, _ = await self.open_agent()
        layer = get_channel_layer()
        real_group_send = layer.group_send

        async def failing_group_send(group, message):
            if group.startswith("fh-"):
                raise ConnectionError("channel layer unavailable (test)")
            return await real_group_send(group, message)

        with mock.patch.object(layer, "group_send", side_effect=failing_group_send):
            response = await sync_to_async(self.admin_reset)()
            self.assertEqual(response.status_code, 302)
            await self.assert_closed_now(inbox, timeout=3.0)
