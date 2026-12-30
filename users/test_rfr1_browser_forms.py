"""RFR-1: defects only a real browser showed - how browsers treat our
headers and markup, which Django's test client does not imitate."""
import re
import warnings
from html.parser import HTMLParser

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django_otp import DEVICE_ID_SESSION_KEY
from django_otp.plugins.otp_totp.models import TOTPDevice
from taggit.models import Tag

from blog.models import Category, Post

from .headers import REFERRER_POLICY

FORM_PAGES = ("profile", "two_factor_setup", "two_factor_enroll_confirm", "recovery_address_approve",
              "recovery_address_confirm", "password_reset")


def browser_origin(response, origin):
    """The Origin a browser sends with a form post from this page (Fetch
    standard, "append a request Origin header", same-origin navigation)."""
    return "null" if response.get("Referrer-Policy") == "no-referrer" else origin


class RecoveryFormTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("rfr1-forms", "f@example.test", "x-Long-enough-1")
        self.client = Client(enforce_csrf_checks=True)
        self.client.force_login(self.user)

    def test_browsers_can_submit_the_forms(self):
        for name in FORM_PAGES:
            with self.subTest(page=name):
                page = self.client.get(reverse(name))
                self.assertEqual(page["Referrer-Policy"], REFERRER_POLICY)
                response = self.client.post(
                    reverse(name), {"csrfmiddlewaretoken": str(page.context["csrf_token"])},
                    headers={"origin": browser_origin(page, "http://testserver")})
                self.assertNotEqual(response.status_code, 403)

    def test_a_null_origin_is_still_refused(self):
        page = self.client.get(reverse("profile"))
        response = self.client.post(reverse("profile"), {"csrfmiddlewaretoken": str(page.context["csrf_token"])},
                                    headers={"origin": "null"})
        self.assertEqual(response.status_code, 403)

    def test_the_policy_never_sends_a_path(self):
        self.assertIn(REFERRER_POLICY, ("no-referrer", "origin", "strict-origin"))


class MetaTags(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.found = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag == "meta" and ("name", "description") in attrs:
            self.found.append(dict(attrs))


class DescriptionMarkupTests(TestCase):
    PAYLOAD = "x onfocus=alert(1) style=display:block"

    def check(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        (tag,) = MetaTags(response.content.decode()).found
        self.assertEqual(set(tag), {"name", "content"})
        self.assertIn(self.PAYLOAD, tag["content"])

    def test_a_search_cannot_add_attributes(self):
        self.check(reverse("search") + "?q=x+onfocus%3Dalert(1)+style%3Ddisplay:block")

    def test_a_tag_name_cannot_add_attributes(self):
        # A tag has a page once a published article uses it (Stage 12-E, N-30).
        post = Post.objects.create(
            title="Match report", content="<p>Goals</p>", author=get_user_model().objects.create_user("rfr1-author"),
            category=Category.objects.create(name="News"), status="published", is_published=True, is_approved=True)
        post.tags.add(Tag.objects.create(name=self.PAYLOAD, slug="rfr1"))
        self.check(reverse("tag_posts", args=["rfr1"]))


class EditorNonceTests(TestCase):
    """The editor's inline import map must carry the nonce of the policy sent
    with the page, or an enforced policy stops the editor."""

    def test_every_inline_script_carries_the_nonce(self):
        user = get_user_model().objects.create_superuser("rfr1-nonce", "n@example.test", "x-Long-enough-1")
        device = TOTPDevice.objects.create(user=user, name="authenticator-app", confirmed=True)
        self.client.force_login(user)
        session = self.client.session
        session[DEVICE_ID_SESSION_KEY] = device.persistent_id
        session.save()
        for url in (reverse("post_create"), reverse("admin:blog_post_add")):
            with self.subTest(url=url):
                page = self.client.get(url)
                self.assertEqual(page.status_code, 200)
                policy = page.get("Content-Security-Policy") or page["Content-Security-Policy-Report-Only"]
                nonce = re.search(r"'nonce-([^']+)'", policy).group(1)
                inline = [tag for tag in re.findall(r"<script\b[^>]*>", page.content.decode())
                          if "src=" not in tag and "application/json" not in tag]
                self.assertTrue(any("importmap" in tag for tag in inline))
                for tag in inline:
                    self.assertIn(f'nonce="{nonce}"', tag)

    def test_the_editor_configuration_is_complete(self):
        """An extension without the ones it needs stops the editor in the
        browser; on the server the library only warns."""
        from blog.forms import PostForm

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            PostForm().as_p()
            str(PostForm().media)
