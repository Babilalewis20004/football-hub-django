"""Consolidated remediation, workstream B: editorial workflow integrity.

Revision-bound approval, explicit transitions, shared authorization in the
views and the admin, loss of authority on role revocation, sanitization on
every path, bounded comments, slug safety and the outbox announcement.
"""
import threading
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django_otp import DEVICE_ID_SESSION_KEY
from django_otp.plugins.otp_totp.models import TOTPDevice

from blog import workflow
from blog.models import Category, Comment, Post
from blog.sanitize import clean_html
from core.models import OutboxEvent

User = get_user_model()
PASSWORD = "Password123!"


class WorkflowBase(TestCase):
    def setUp(self):
        call_command("setup_roles")
        self.author = self._user("author", "Author")
        self.other_author = self._user("other_author", "Author")
        self.editor = self._user("editor", "Editor")
        self.editor2 = self._user("editor2", "Editor")
        self.reader = self._user("reader", "Reader")
        self.category = Category.objects.create(name="Premier League")
        self.post = Post.objects.create(
            title="A Draft Post For Review", author=self.author,
            category=self.category, content="<p>Draft content.</p>",
        )

    def _user(self, username, group):
        user = User.objects.create_user(username=username, email=f"{username}@test.com", password=PASSWORD)
        user.groups.add(Group.objects.get(name=group))
        return user

    def login(self, username):
        self.client.logout()
        self.assertTrue(self.client.login(username=username, password=PASSWORD))

    def fresh(self):
        self.post.refresh_from_db()
        return self.post

    def to_review(self):
        Post.objects.filter(pk=self.post.pk).update(status="in_review")
        return self.fresh()

    def approve(self, username="editor"):
        self.login(username)
        return self.client.post(reverse("post_approve", kwargs={"slug": self.post.slug}),
                                {"expected_revision": self.fresh().revision})

    def editor_edit(self, content, username="editor"):
        self.login(username)
        post = self.fresh()
        return self.client.post(reverse("post_update", kwargs={"slug": post.slug}), {
            "title": post.title, "category": self.category.pk, "content": content,
            "expected_revision": post.revision,
        })

    def admin_login(self, user):
        self.client.force_login(user)
        session = self.client.session
        device = TOTPDevice.objects.create(user=user, name="d", confirmed=True)
        session[DEVICE_ID_SESSION_KEY] = device.persistent_id
        session.save()

    def admin_change(self, user, **extra):
        self.admin_login(user)
        data = {
            "title": self.post.title, "slug": self.post.slug, "author": self.author.pk,
            "category": self.category.pk, "content": "<p>Admin edit.</p>", "tags": "",
            "excerpt": "", "seo_title": "", "seo_description": "",
            "expected_revision": self.fresh().revision,
        }
        data.update(extra)
        return self.client.post(reverse("admin:blog_post_change", args=[self.post.pk]), data)


class RevisionBoundApprovalTests(WorkflowBase):

    def test_approval_records_the_reviewed_revision(self):
        self.to_review()
        self.assertEqual(self.approve().status_code, 302)
        post = self.fresh()
        self.assertEqual((post.status, post.approved_revision, post.approved_by_id),
                         ("approved", post.revision, self.editor.pk))

    def test_change_after_approval_drops_the_approval(self):
        self.to_review()
        self.approve()
        approved_at = self.fresh().revision
        self.assertEqual(self.editor_edit("<p>Rewritten after approval.</p>").status_code, 302)

        post = self.fresh()
        self.assertEqual(post.revision, approved_at + 1)
        self.assertEqual(post.status, "in_review")
        self.assertIsNone(post.approved_revision)
        self.assertFalse(post.is_approved)

    def test_publish_refuses_an_unapproved_revision(self):
        Post.objects.filter(pk=self.post.pk).update(status="approved", is_approved=True)  # no approved_revision
        self.login("editor")
        response = self.client.post(reverse("post_publish", kwargs={"slug": self.post.slug}),
                                    {"expected_revision": self.fresh().revision})
        self.assertEqual(response.status_code, 409)
        self.assertFalse(self.fresh().is_published)

    def test_approve_with_a_stale_revision_is_a_conflict(self):
        self.to_review()
        self.login("editor")
        response = self.client.post(reverse("post_approve", kwargs={"slug": self.post.slug}),
                                    {"expected_revision": self.fresh().revision + 1})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.fresh().status, "in_review")

    def test_approve_without_a_revision_is_refused(self):
        self.to_review()
        self.login("editor")
        response = self.client.post(reverse("post_approve", kwargs={"slug": self.post.slug}))
        self.assertEqual(response.status_code, 409)
        self.assertIsNone(self.fresh().approved_revision)

    def test_tag_change_is_a_new_revision(self):
        self.to_review()
        self.approve()
        before = self.fresh().revision
        self.login("editor")
        post = self.fresh()
        self.client.post(reverse("post_update", kwargs={"slug": post.slug}), {
            "title": post.title, "category": self.category.pk, "content": post.content,
            "tags": "transfers", "expected_revision": post.revision,
        })
        post = self.fresh()
        self.assertEqual(post.revision, before + 1)
        self.assertIsNone(post.approved_revision)

    def test_unchanged_save_keeps_the_approval(self):
        self.to_review()
        self.approve()
        post = self.fresh()
        post.save()
        post.refresh_from_db()
        self.assertEqual(post.approved_revision, post.revision)

    def test_stale_edit_form_is_refused(self):
        self.login("editor")
        post = self.fresh()
        response = self.client.post(reverse("post_update", kwargs={"slug": post.slug}), {
            "title": post.title, "category": self.category.pk, "content": "<p>Old tab.</p>",
            "expected_revision": post.revision + 5,
        })
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.fresh().content, "<p>Draft content.</p>")

    def test_editor_edit_of_a_live_post_waits_for_another_editor(self):
        # Was re-approved by the editor who made it: an approval of one's own
        # change (Stage 12-E).
        Post.objects.filter(pk=self.post.pk).update(
            status="published", is_published=True, is_approved=True, approved_revision=1)
        self.editor_edit("<p>Corrected score.</p>")
        post = self.fresh()
        self.assertTrue(post.is_published)
        self.assertEqual((post.revision, post.approved_revision, post.last_edited_by_id), (2, 1, self.editor.pk))
        self.assertTrue(post.has_unreviewed_changes)

        self.assertEqual(self.approve("editor").status_code, 403)
        self.assertTrue(self.fresh().has_unreviewed_changes)
        self.assertEqual(self.approve("editor2").status_code, 302)
        post = self.fresh()
        self.assertEqual((post.status, post.approved_revision, post.approved_by_id), ("published", 2, self.editor2.pk))
        self.assertFalse(post.has_unreviewed_changes)

    @override_settings(BLOG_ALLOW_SELF_APPROVAL=True)
    def test_editor_edit_of_a_live_post_with_self_approval_allowed(self):
        Post.objects.filter(pk=self.post.pk).update(
            status="published", is_published=True, is_approved=True, approved_revision=1)
        self.editor_edit("<p>Corrected score.</p>")
        post = self.fresh()
        self.assertEqual((post.revision, post.approved_revision, post.approved_by_id), (2, 2, self.editor.pk))

    def test_shell_edit_of_a_live_post_is_flagged_unreviewed(self):
        Post.objects.filter(pk=self.post.pk).update(
            status="published", is_published=True, is_approved=True, approved_revision=1)
        post = self.fresh()
        post.content = "<p>Changed outside the workflow.</p>"
        post.save()
        post.refresh_from_db()
        self.assertTrue(post.has_unreviewed_changes)


class SeparationOfDutiesTests(WorkflowBase):

    def setUp(self):
        super().setUp()
        self.own = Post.objects.create(title="Editor's Own Column", author=self.editor,
                                       category=self.category, content="<p>Mine.</p>", status="in_review")

    def _approve_own(self):
        self.login("editor")
        return self.client.post(reverse("post_approve", kwargs={"slug": self.own.slug}),
                                {"expected_revision": self.own.revision})

    def test_editor_cannot_approve_their_own_post(self):
        self.assertEqual(self._approve_own().status_code, 403)
        self.own.refresh_from_db()
        self.assertEqual(self.own.status, "in_review")

    @override_settings(BLOG_ALLOW_SELF_APPROVAL=True)
    def test_self_approval_can_be_enabled_explicitly(self):
        self.assertEqual(self._approve_own().status_code, 302)

    def test_another_editor_can_approve_it(self):
        self.login("editor2")
        response = self.client.post(reverse("post_approve", kwargs={"slug": self.own.slug}),
                                    {"expected_revision": self.own.revision})
        self.assertEqual(response.status_code, 302)


class TransitionAuthorizationTests(WorkflowBase):

    def test_request_changes_requires_login(self):
        self.to_review()
        self.client.logout()
        response = self.client.post(reverse("post_request_changes", kwargs={"slug": self.post.slug}),
                                    {"feedback": "x"})
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response.url)
        self.assertEqual(self.fresh().status, "in_review")

    def test_approve_only_from_review(self):
        self.login("editor")
        response = self.client.post(reverse("post_approve", kwargs={"slug": self.post.slug}),
                                    {"expected_revision": self.post.revision})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.fresh().status, "draft")

    def test_feedback_is_bounded(self):
        self.to_review()
        self.login("editor")
        self.client.post(reverse("post_request_changes", kwargs={"slug": self.post.slug}),
                         {"feedback": "x" * 10000, "expected_revision": self.fresh().revision})
        self.assertEqual(len(self.fresh().editor_feedback), workflow.FEEDBACK_MAX_CHARS)

    def test_notification_for_a_long_title_fits_the_column(self):
        Post.objects.filter(pk=self.post.pk).update(title="T" * 255, status="in_review")
        self.approve()  # would raise DataError on PostgreSQL if not truncated

    def test_unpublish_then_republish_without_review_only_if_unchanged(self):
        self.to_review()
        self.approve()
        self.login("editor")
        self.client.post(reverse("post_publish", kwargs={"slug": self.post.slug}),
                         {"expected_revision": self.fresh().revision})
        self.assertTrue(self.fresh().is_published)
        response = self.client.post(reverse("post_unpublish", kwargs={"slug": self.post.slug}),
                                    {"expected_revision": self.fresh().revision})
        self.assertEqual(response.status_code, 302)
        post = self.fresh()
        self.assertEqual((post.is_published, post.status), (False, "approved"))

    def test_reader_cannot_unpublish(self):
        Post.objects.filter(pk=self.post.pk).update(status="published", is_published=True)
        self.login("reader")
        response = self.client.post(reverse("post_unpublish", kwargs={"slug": self.post.slug}))
        self.assertEqual(response.status_code, 403)
        self.assertTrue(self.fresh().is_published)


class RoleRevocationTests(WorkflowBase):

    def _demote(self):
        self.author.groups.clear()
        self.author.groups.add(Group.objects.get(name="Reader"))

    def test_demoted_author_cannot_edit_their_draft(self):
        self._demote()
        self.login("author")
        response = self.client.post(reverse("post_update", kwargs={"slug": self.post.slug}), {
            "title": self.post.title, "category": self.category.pk, "content": "<p>After demotion.</p>",
        })
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.fresh().content, "<p>Draft content.</p>")

    def test_demoted_author_cannot_submit_or_withdraw(self):
        self._demote()
        self.login("author")
        response = self.client.post(reverse("post_submit_for_review", kwargs={"slug": self.post.slug}))
        self.assertEqual(response.status_code, 403)
        self.to_review()
        response = self.client.post(reverse("post_withdraw_from_review", kwargs={"slug": self.post.slug}))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.fresh().status, "in_review")

    def test_inactive_editor_cannot_approve(self):
        self.to_review()
        self.login("editor")
        User.objects.filter(pk=self.editor.pk).update(is_active=False)
        response = self.client.post(reverse("post_approve", kwargs={"slug": self.post.slug}),
                                    {"expected_revision": self.post.revision})
        # An inactive account is no longer authenticated: bounced to login.
        self.assertIn(reverse("login"), response.url)
        self.assertEqual(self.fresh().status, "in_review")


@override_settings(ACCOUNT_EMAIL_ORIGIN="https://hub.example.test")
class OutboxAnnouncementTests(WorkflowBase):

    def setUp(self):
        super().setUp()
        patcher = mock.patch("core.outbox._queue_delivery", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _event(self):
        return OutboxEvent.objects.get(kind=workflow.TELEGRAM_ANNOUNCE)

    def _unpublish(self):
        self.client.post(reverse("post_unpublish", kwargs={"slug": self.post.slug}),
                         {"expected_revision": self.fresh().revision})

    def _publish(self):
        self.to_review()
        self.approve()
        self.login("editor")
        return self.client.post(reverse("post_publish", kwargs={"slug": self.post.slug}),
                                {"expected_revision": self.fresh().revision})

    @mock.patch("blog.services.telegram.announce")
    def test_publish_queues_one_announcement_and_never_calls_telegram_inline(self, announce):
        self.assertEqual(self._publish().status_code, 302)
        announce.assert_not_called()
        self.assertEqual(OutboxEvent.objects.filter(kind=workflow.TELEGRAM_ANNOUNCE).count(), 1)

    def test_republish_does_not_queue_a_second_announcement(self):
        self._publish()
        self.client.post(reverse("post_unpublish", kwargs={"slug": self.post.slug}),
                         {"expected_revision": self.fresh().revision})
        self.client.post(reverse("post_publish", kwargs={"slug": self.post.slug}),
                         {"expected_revision": self.fresh().revision})
        self.assertEqual(OutboxEvent.objects.filter(kind=workflow.TELEGRAM_ANNOUNCE).count(), 1)

    @override_settings(TELEGRAM_BOT_TOKEN="", TELEGRAM_CHANNEL_ID="")
    def test_unconfigured_telegram_is_skipped_not_failed(self):
        from core import outbox

        self._publish()
        event = OutboxEvent.objects.get(kind=workflow.TELEGRAM_ANNOUNCE)
        self.assertEqual(outbox.deliver(event.pk), OutboxEvent.STATE_SKIPPED)

    @override_settings(TELEGRAM_BOT_TOKEN="t", TELEGRAM_CHANNEL_ID="1")
    def test_delivery_marks_the_post_announced_once(self):
        from core import outbox

        self._publish()
        event = OutboxEvent.objects.get(kind=workflow.TELEGRAM_ANNOUNCE)
        with mock.patch("blog.services.telegram._send_message", new_callable=mock.AsyncMock) as send:
            self.assertEqual(outbox.deliver(event.pk), OutboxEvent.STATE_DELIVERED)
            self.assertIsNone(outbox.deliver(event.pk))  # already delivered: not claimable
        send.assert_called_once()
        self.assertIsNotNone(self.fresh().telegram_announced_at)
        # The configured address, not the Host of the request that published.
        self.assertTrue(send.call_args.args[2].endswith(f"https://hub.example.test{self.post.get_absolute_url()}"))

    # Stage 12-E (N-12, N-13): what is announced is decided on delivery, and
    # a message that may be in the channel already is never sent again.

    @override_settings(TELEGRAM_BOT_TOKEN="t", TELEGRAM_CHANNEL_ID="1")
    def test_refused_message_is_tried_again(self):
        from blog.services.telegram import NotSent
        from core import outbox

        self._publish()
        with mock.patch("blog.services.telegram.announce", side_effect=NotSent("Forbidden")):
            self.assertEqual(outbox.deliver(self._event().pk), OutboxEvent.STATE_PENDING)
        event = self._event()
        self.assertEqual((event.attempts, event.last_error), (1, "not sent: Forbidden"))
        self.assertIsNone(self.fresh().telegram_announced_at)

    @override_settings(TELEGRAM_BOT_TOKEN="t", TELEGRAM_CHANNEL_ID="1")
    def test_unanswered_message_waits_for_an_operator(self):
        from telegram.error import TimedOut

        from core import outbox

        self._publish()
        with mock.patch("blog.services.telegram.announce", side_effect=TimedOut()) as announce:
            with self.assertLogs("security", "WARNING") as logs:
                self.assertEqual(outbox.deliver(self._event().pk), OutboxEvent.STATE_UNCLEAR)
            self.assertIsNone(outbox.deliver(self._event().pk))
            self.assertEqual(outbox.dispatch_due(), [])
        announce.assert_called_once()
        self.assertIn("outbox.unclear", "".join(logs.output))

    @override_settings(TELEGRAM_BOT_TOKEN="t", TELEGRAM_CHANNEL_ID="1")
    def test_process_that_died_while_sending_is_not_repeated(self):
        from core import outbox

        self._publish()
        OutboxEvent.objects.filter(pk=self._event().pk).update(
            state=OutboxEvent.STATE_DELIVERING, attempts=1, lease_until=timezone.now() - timedelta(seconds=1))
        with mock.patch("blog.services.telegram.announce") as announce:
            self.assertEqual(outbox.deliver(self._event().pk), OutboxEvent.STATE_UNCLEAR)
        announce.assert_not_called()

    @override_settings(TELEGRAM_BOT_TOKEN="t", TELEGRAM_CHANNEL_ID="1")
    def test_unpublished_before_delivery_then_published_again(self):
        from core import outbox

        self._publish()
        self._unpublish()
        with mock.patch("blog.services.telegram.announce") as announce:
            self.assertEqual(outbox.deliver(self._event().pk), OutboxEvent.STATE_SKIPPED)
            announce.assert_not_called()
            self.client.post(reverse("post_publish", kwargs={"slug": self.post.slug}),
                             {"expected_revision": self.fresh().revision})
            self.assertEqual(outbox.deliver(self._event().pk), OutboxEvent.STATE_DELIVERED)
        announce.assert_called_once()

    @override_settings(TELEGRAM_BOT_TOKEN="t", TELEGRAM_CHANNEL_ID="1", ACCOUNT_EMAIL_ORIGIN="")
    def test_no_announcement_without_the_address_of_the_site(self):
        from core import outbox

        self._publish()
        with mock.patch("blog.services.telegram.announce") as announce:
            self.assertEqual(outbox.deliver(self._event().pk), OutboxEvent.STATE_PENDING)
        announce.assert_not_called()
        self.assertEqual(self._event().last_error, "ACCOUNT_EMAIL_ORIGIN is not set")


class AdminWorkflowTests(WorkflowBase):

    def test_admin_form_cannot_publish_or_approve(self):
        root = User.objects.create_superuser("root", "root@test.com", PASSWORD)
        response = self.admin_change(root, status="published", is_published="on", is_approved="on",
                                     approved_revision=1, revision=1)
        self.assertEqual(response.status_code, 302)
        post = self.fresh()
        self.assertEqual((post.status, post.is_published, post.is_approved, post.approved_revision),
                         ("draft", False, False, None))

    def test_staff_editor_cannot_reassign_the_author(self):
        User.objects.filter(pk=self.editor.pk).update(is_staff=True)
        self.editor.refresh_from_db()
        self.admin_change(self.editor, author=self.editor.pk)
        self.assertEqual(self.fresh().author_id, self.author.pk)

    def test_admin_refuses_a_stale_form(self):
        root = User.objects.create_superuser("root", "root@test.com", PASSWORD)
        response = self.admin_change(root, expected_revision=self.post.revision + 3)
        self.assertEqual(response.status_code, 200)  # form error, not saved
        self.assertEqual(self.fresh().content, "<p>Draft content.</p>")


class VisibilityAndCommentTests(WorkflowBase):

    def test_draft_is_404_for_other_users_and_anonymous(self):
        url = self.post.get_absolute_url()
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 404)
        self.login("other_author")
        self.assertEqual(self.client.get(url).status_code, 404)
        self.login("author")
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_no_comments_on_unpublished_posts(self):
        self.login("author")
        response = self.client.post(self.post.get_absolute_url(), {"content": "Self-comment"})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Comment.objects.exists())

    def _published(self):
        Post.objects.filter(pk=self.post.pk).update(status="published", is_published=True)
        return self.fresh()

    @override_settings(COMMENT_MAX_CHARS=50)
    def test_comment_length_is_bounded(self):
        post = self._published()
        self.login("reader")
        response = self.client.post(post.get_absolute_url(), {"content": "x" * 51})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Comment.objects.exists())

    @override_settings(COMMENT_RATE_LIMIT=2, COMMENT_RATE_WINDOW=600)
    def test_comment_rate_limit(self):
        post = self._published()
        self.login("reader")
        for n in range(2):
            self.client.post(post.get_absolute_url(), {"content": f"comment {n}"})
        response = self.client.post(post.get_absolute_url(), {"content": "one too many"})
        self.assertEqual(response.status_code, 429)
        self.assertEqual(Comment.objects.count(), 2)

    @override_settings(COMMENTS_PER_PAGE=5)
    def test_comments_are_paginated(self):
        post = self._published()
        Comment.objects.bulk_create(Comment(post=post, user=self.reader, content=f"c{n}") for n in range(12))
        response = self.client.get(post.get_absolute_url())
        self.assertEqual(len(response.context["comments"].object_list), 5)
        response = self.client.get(post.get_absolute_url() + "?cpage=3")
        self.assertEqual(len(response.context["comments"].object_list), 2)

    def test_search_query_is_bounded_and_not_logged(self):
        self._published()
        secret_like = "q" * 300
        with self.assertLogs("blog", level="INFO") as logs:
            response = self.client.get(reverse("search"), {"q": secret_like})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["query"]), 100)
        self.assertFalse(any("qqqq" in line for line in logs.output))


class SanitizationTests(WorkflowBase):

    def test_policy_strips_scriptable_urls_and_attributes(self):
        dirty = ('<p style="x" onclick="a()">Hi <a href="javascript:alert(1)">x</a>'
                 '<img src="data:image/png;base64,AAAA" onerror="b()"><img src="http://example.com/a.png">'
                 '<iframe src="https://evil.example"></iframe><svg><script>c()</script></svg></p>')
        clean = clean_html(dirty)
        for bad in ("javascript:", "onclick", "onerror", "style=", "data:image", "<iframe", "<svg",
                    "<script", "http://example.com/a.png"):
            self.assertNotIn(bad, clean)

    def test_an_address_the_filter_cannot_read_is_dropped(self):
        # nh3 keeps an attribute when its filter raises an error, and
        # urlsplit() raises one for characters such as these.
        for address in ("http://a\u2100@example.com/a.png", "https://a\uff0f@example.com/a.png", "/\t/example.com/a.png"):
            with self.subTest(address=ascii(address)):
                self.assertEqual(clean_html(f'<img src="{address}" alt="x">'), '<img alt="x">')

    def test_links_get_safe_rel(self):
        self.assertIn('rel="noopener noreferrer nofollow"', clean_html('<a href="https://example.com">x</a>'))

    def test_template_filter_sanitizes_rows_written_around_save(self):
        Post.objects.filter(pk=self.post.pk).update(
            content='<p>ok</p><script>alert(1)</script>', status="published", is_published=True)
        response = self.client.get(self.fresh().get_absolute_url())
        self.assertNotContains(response, "<script>alert(1)</script>")
        self.assertContains(response, "<p>ok</p>")


class SlugTests(WorkflowBase):

    def test_long_titles_fit_the_slug_column(self):
        title = "A very long headline " * 12
        first = Post.objects.create(title=title, author=self.author, category=self.category, content="x")
        second = Post.objects.create(title=title, author=self.author, category=self.category, content="x")
        self.assertLessEqual(len(first.slug), 50)
        self.assertLessEqual(len(second.slug), 50)
        self.assertNotEqual(first.slug, second.slug)

    def test_colliding_slug_at_insert_is_retried(self):
        taken = Post.objects.create(title="Same Title", author=self.author, category=self.category, content="x")
        real = Post._free_slug
        calls = []

        def racing(post):
            calls.append(1)
            return taken.slug if len(calls) == 1 else real(post)

        with mock.patch.object(Post, "_free_slug", racing):
            other = Post.objects.create(title="Same Title", author=self.author, category=self.category, content="x")
        self.assertNotEqual(other.slug, taken.slug)
        self.assertEqual(len(calls), 2)

    def test_long_category_names_fit(self):
        a = Category.objects.create(name="Category " * 11)
        b = Category.objects.create(name=("Category " * 11) + "B")
        self.assertLessEqual(len(a.slug), 50)
        self.assertLessEqual(len(b.slug), 50)


class ProtectedAuthorTests(WorkflowBase):

    def test_account_with_posts_is_not_deleted(self):
        self.login("author")
        response = self.client.post(reverse("delete_account"), {"password": PASSWORD})
        self.assertEqual(response.status_code, 200)
        self.assertIn("still has posts", response.context["delete_error"])
        self.assertTrue(User.objects.filter(pk=self.author.pk).exists())
        self.assertTrue(Post.objects.filter(pk=self.post.pk).exists())

    def test_deleting_a_category_with_posts_is_refused(self):
        from django.db.models import ProtectedError

        with self.assertRaises(ProtectedError):
            self.category.delete()


class ConcurrentTransitionTests(TransactionTestCase):
    """PostgreSQL row locks serialize two editors acting on one post (Phase 3
    item D). Each thread has its own database connection."""

    def setUp(self):
        call_command("setup_roles")
        self.editors = []
        for name in ("ed_a", "ed_b"):
            user = User.objects.create_user(username=name, password=PASSWORD)
            user.groups.add(Group.objects.get(name="Editor"))
            self.editors.append(User.objects.get(pk=user.pk))
        author = User.objects.create_user(username="writer", password=PASSWORD)
        category = Category.objects.create(name="Race")
        self.post = Post.objects.create(title="Concurrent publish", author=author, category=category,
                                        content="x", status="approved", is_approved=True)
        Post.objects.filter(pk=self.post.pk).update(approved_revision=1)

    def test_two_concurrent_publishes_publish_once_and_queue_one_announcement(self):
        if connection.vendor != "postgresql":
            self.skipTest("row-lock behaviour is verified on PostgreSQL")
        barrier = threading.Barrier(2)
        results = []

        def run(editor):
            try:
                barrier.wait(timeout=10)
                workflow.publish(editor, self.post.slug, 1)
                results.append("ok")
            except workflow.TransitionError as exc:
                results.append(exc.status)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=run, args=(e,)) for e in self.editors]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertEqual(sorted(map(str, results)), ["409", "ok"])
        self.assertEqual(OutboxEvent.objects.filter(kind=workflow.TELEGRAM_ANNOUNCE).count(), 1)

    def test_concurrent_edits_get_distinct_revisions(self):
        if connection.vendor != "postgresql":
            self.skipTest("row-lock behaviour is verified on PostgreSQL")
        barrier = threading.Barrier(2)
        errors = []

        def edit(text):
            try:
                barrier.wait(timeout=10)
                post = Post.objects.get(pk=self.post.pk)
                post.content = text
                post.save()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=edit, args=(t,)) for t in ("<p>one</p>", "<p>two</p>")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(Post.objects.get(pk=self.post.pk).revision, 3)
