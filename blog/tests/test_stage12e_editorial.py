"""Stage 12-E, workstream E3: hidden posts, stale forms and self-approval.

* FR-04: whatever somebody tries with a post they may not see, the answer is
  the one for a post that does not exist.
* No form writes over a revision its author has not seen, in the site or in
  the admin.
* Nobody approves a text whose latest change is their own.
"""
from unittest import mock

from django.contrib.contenttypes.models import ContentType
from django.db import IntegrityError, connection, transaction
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from taggit.models import Tag

from blog import permissions, workflow
from blog.models import Bookmark, Post

from .test_workflow_security import PASSWORD, User, WorkflowBase

HIDDEN = ("draft", "in_review", "needs_changes", "approved")
POST_ONLY = (
    "post_submit_for_review", "post_withdraw_from_review", "post_approve", "post_request_changes",
    "post_publish", "post_unpublish",
)
ENGAGEMENT = ("like_post", "bookmark_post")

# transition -> (who may, status it starts from)
TRANSITIONS = {
    "post_submit_for_review": ("author", "draft"),
    "post_withdraw_from_review": ("author", "in_review"),
    "post_approve": ("editor", "in_review"),
    "post_request_changes": ("editor", "in_review"),
    "post_publish": ("editor", "approved"),
    "post_unpublish": ("editor", "published"),
    "post_update": ("author", "draft"),
    "post_delete": ("editor", "draft"),
}


class EditorialBase(WorkflowBase):
    def set_status(self, status, **fields):
        live = status == "published"
        approved = {"approved_revision": 1, "is_approved": True} if status in ("approved", "published") else {}
        Post.objects.filter(pk=self.post.pk).update(status=status, is_published=live, **{**approved, **fields})
        return self.fresh()

    def act(self, name, slug=None, **data):
        post = self.post
        return self.client.post(reverse(name, kwargs={"slug": slug or post.slug}), {
            "title": post.title, "category": self.category.pk, "content": "<p>Changed.</p>",
            "feedback": "Why?", **{k: v for k, v in data.items() if v is not None},
        })


class HiddenPostTests(EditorialBase):

    def assertLikeMissing(self, method, name, **data):
        def ask(slug):
            return getattr(self.client, method)(reverse(name, kwargs={"slug": slug}), data)

        hidden, missing = ask(self.post.slug), ask("no-such-post")
        self.assertEqual((hidden.status_code, missing.status_code), (404, 404), name)
        if method != "head":
            self.assertEqual(hidden.content.replace(self.post.slug.encode(), b"SLUG"),
                             missing.content.replace(b"no-such-post", b"SLUG"))

    def test_every_way_in_answers_like_a_missing_post(self):
        for status in HIDDEN:
            self.set_status(status)
            for user in ("reader", "other_author"):
                self.login(user)
                with self.subTest(status=status, user=user):
                    for name in ("post_detail", "post_update", "post_delete"):
                        self.assertLikeMissing("get", name)
                        self.assertLikeMissing("head", name)
                        self.assertLikeMissing("post", name, content="x", expected_revision=1)
                    for name in (*POST_ONLY, *ENGAGEMENT):
                        self.assertLikeMissing("post", name, expected_revision=1)
            self.assertEqual(self.fresh().status, status)

    def test_nobody_waits_for_a_lock_on_a_post_they_may_not_see(self):
        self.login("other_author")
        with CaptureQueriesContext(connection) as queries:
            self.act("post_submit_for_review", expected_revision=1)
        posts = [q["sql"] for q in queries.captured_queries if '"blog_post"' in q["sql"]]
        self.assertTrue(posts)
        self.assertFalse([sql for sql in posts if "FOR UPDATE" in sql])

    def test_a_post_hidden_while_waiting_for_the_lock_is_hidden(self):
        # Seen unlocked, unpublished by somebody else, then locked.
        self.set_status("published")
        real = workflow.find

        def unpublished_meanwhile(user, **lookup):
            post = real(user, **lookup)
            self.set_status("approved")
            return post

        with mock.patch.object(workflow, "find", unpublished_meanwhile), \
                self.assertRaisesMessage(workflow.Http404, workflow.NOT_FOUND):
            with transaction.atomic():
                workflow.lock(self.reader, slug=self.post.slug)

    def test_what_one_can_see_but_not_do_is_forbidden(self):
        self.set_status("published")
        self.login("reader")
        for name in (*POST_ONLY, "post_update", "post_delete"):
            with self.subTest(name=name):
                self.assertEqual(self.act(name, expected_revision=1).status_code, 403)
        for name in ("post_update", "post_delete"):
            self.assertEqual(self.client.get(reverse(name, kwargs={"slug": self.post.slug})).status_code, 403)

        self.set_status("in_review")
        self.login("author")
        for name in ("post_approve", "post_request_changes", "post_publish", "post_unpublish", "post_delete"):
            with self.subTest(name=name, user="author"):
                self.assertEqual(self.act(name, expected_revision=1).status_code, 403)

    def test_visitors_are_asked_to_sign_in_whether_or_not_it_exists(self):
        self.client.logout()
        for name in (*POST_ONLY, *ENGAGEMENT, "post_update", "post_delete"):
            for slug in (self.post.slug, "no-such-post"):
                with self.subTest(name=name, slug=slug):
                    response = self.act(name, slug=slug)
                    self.assertEqual(response.status_code, 302)
                    self.assertTrue(response.url.startswith(reverse("login")))

    def test_the_rule_and_the_query_agree(self):
        ids = {}
        for status in (*HIDDEN, "published"):
            ids[status] = Post.objects.create(title=f"One {status}", author=self.author, category=self.category,
                                              content="x", status=status, is_published=status == "published").pk
        for user in (self.author, self.other_author, self.editor, self.reader):
            with self.subTest(user=user.username):
                user = User.objects.get(pk=user.pk)
                by_rule = {p.pk for p in Post.objects.all() if permissions.can_view_post(user, p)}
                self.assertEqual(set(Post.objects.visible_to(user).values_list("pk", flat=True)), by_rule)
        self.assertEqual(set(Post.objects.published().values_list("pk", flat=True)), {ids["published"]})


class StaleFormTests(EditorialBase):

    def test_every_change_needs_the_revision_it_was_decided_on(self):
        for name, (user, status) in TRANSITIONS.items():
            self.login(user)
            before = self.set_status(status, revision=1)
            for revision in (None, "", "abc", "0", "2", "1.0", "-1"):
                with self.subTest(name=name, revision=revision):
                    response = self.act(name, expected_revision=revision)
                    self.assertEqual(response.status_code, 409)
                    self.assertIn(workflow.STALE.encode(), response.content)
                    after = Post.objects.get(pk=self.post.pk)
                    self.assertEqual((after.status, after.content, after.revision),
                                     (before.status, before.content, before.revision))

    def test_with_it_every_change_goes_through(self):
        for name, (user, status) in TRANSITIONS.items():
            self.login(user)
            self.set_status(status, revision=1)
            with self.subTest(name=name):
                self.assertEqual(self.act(name, expected_revision=1).status_code, 302)

    def test_a_stale_form_is_refused_before_its_other_mistakes(self):
        self.login("author")
        response = self.act("post_update", expected_revision=7, title="")
        self.assertEqual(response.status_code, 409)

    def test_the_pages_send_it(self):
        self.login("editor")
        url = reverse("post_delete", kwargs={"slug": self.post.slug})
        self.assertContains(self.client.get(url), '<input type="hidden" name="expected_revision" value="1">', html=True)
        for status, buttons in {"in_review": 2, "approved": 1, "published": 1}.items():
            self.set_status(status)
            page = self.client.get(reverse("editor_dashboard")).content.decode()
            forms = [f for f in page.split("<form")[1:] if f"/post/{self.post.slug}/" in f.split(">")[0]]
            self.assertEqual(len(forms), buttons)
            for form in forms:
                self.assertIn('name="expected_revision" value="1"', form.split("</form>")[0])

    def test_the_status_marks_cannot_disagree(self):
        for fields in ({"is_published": True}, {"status": "published"}):
            with self.subTest(fields=fields), self.assertRaises(IntegrityError), transaction.atomic():
                Post.objects.filter(pk=self.post.pk).update(**fields)


class FourEyesTests(EditorialBase):

    def test_whoever_changed_it_last_does_not_approve_it(self):
        self.set_status("in_review")
        self.assertEqual(self.editor_edit("<p>Rewritten by an editor.</p>", "editor").status_code, 302)
        self.assertEqual(self.fresh().last_edited_by_id, self.editor.pk)
        self.assertEqual(self.approve("editor").status_code, 403)
        self.assertEqual(self.approve("editor2").status_code, 302)
        self.assertEqual(self.fresh().approved_by_id, self.editor2.pk)

    def test_the_author_does_not_approve_what_an_editor_changed(self):
        own = Post.objects.create(title="Editor's own column", author=self.editor, category=self.category,
                                  content="x", status="in_review")
        Post.objects.filter(pk=own.pk).update(last_edited_by=self.editor2)
        self.assertFalse(permissions.can_approve(User.objects.get(pk=self.editor.pk), Post.objects.get(pk=own.pk)))

    def test_a_tag_change_counts_as_a_change(self):
        self.set_status("in_review")
        self.login("editor")
        self.client.post(reverse("post_update", kwargs={"slug": self.post.slug}), {
            "title": self.post.title, "category": self.category.pk, "content": self.post.content,
            "tags": "transfers", "expected_revision": 1})
        post = self.fresh()
        self.assertEqual((post.revision, post.last_edited_by_id), (2, self.editor.pk))
        self.assertEqual(self.approve("editor").status_code, 403)

    def test_an_edit_without_changes_makes_nobody_the_editor(self):
        self.set_status("in_review")
        self.editor_edit(self.post.content, "editor")
        post = self.fresh()
        self.assertEqual((post.revision, post.last_edited_by_id), (1, None))
        self.assertEqual(self.approve("editor").status_code, 302)

    def test_unpublishing_unapproved_changes_sends_them_to_review(self):
        self.set_status("published")
        self.editor_edit("<p>Live change.</p>", "editor")
        self.act("post_unpublish", expected_revision=2)
        post = self.fresh()
        self.assertEqual((post.status, post.approved_revision, post.is_approved), ("in_review", None, False))

    def test_buttons_only_where_they_would_work(self):
        self.set_status("in_review", last_edited_by=self.editor)
        url = reverse("post_approve", kwargs={"slug": self.post.slug})
        self.login("editor")
        self.assertNotContains(self.client.get(reverse("editor_dashboard")), url)
        self.login("editor2")
        self.assertContains(self.client.get(reverse("editor_dashboard")), url)
        self.set_status("published", revision=2)  # live, with changes nobody approved
        self.assertContains(self.client.get(reverse("editor_dashboard")), "Approve changes")


class AdminTests(EditorialBase):

    def setUp(self):
        super().setUp()
        self.root = User.objects.create_superuser("root", "root@test.com", PASSWORD)
        self.url = reverse("admin:blog_post_change", args=[self.post.pk])

    def test_a_form_without_a_revision_is_refused(self):
        response = self.admin_change(self.root, expected_revision="")
        self.assertEqual(response.status_code, 200)
        self.assertIn("expected_revision", response.context["adminform"].form.errors)
        self.assertEqual(self.fresh().content, "<p>Draft content.</p>")

    def test_what_happened_since_the_page_was_read_is_kept(self):
        # An approval does not make a new revision, so the form is not stale;
        # its copy of the status must not be written back.
        self.set_status("in_review")
        real = workflow.lock

        def published_meanwhile(user, **lookup):
            self.set_status("published", views=41)
            return real(user, **lookup)

        with mock.patch.object(workflow, "lock", published_meanwhile):
            response = self.admin_change(self.root)
        self.assertEqual(response.status_code, 302)
        post = self.fresh()
        self.assertEqual((post.status, post.is_published, post.views), ("published", True, 41))
        self.assertIn("Admin edit.", post.content)
        self.assertEqual((post.revision, post.approved_revision, post.last_edited_by_id), (2, 1, self.root.pk))

    def _staff(self, user):
        User.objects.filter(pk=user.pk).update(is_staff=True)
        self.admin_login(User.objects.get(pk=user.pk))

    def test_staff_find_only_what_the_site_shows_them(self):
        # Every role holds blog.view_post; in the admin that used to open
        # everybody's drafts to any staff account (N-29).
        missing = reverse("admin:blog_post_change", args=[self.post.pk + 1000])
        for user, sees in ((self.other_author, False), (self.reader, False), (self.author, True), (self.editor, True)):
            with self.subTest(user=user.username):
                self._staff(user)
                listed = self.client.get(reverse("admin:blog_post_changelist"))
                self.assertEqual(listed.status_code, 200)
                (self.assertContains if sees else self.assertNotContains)(listed, self.post.title)
                response = self.client.get(self.url)
                if sees:
                    self.assertEqual(response.status_code, 200)
                else:
                    self.assertEqual((response.status_code, response.url),
                                     (302, self.client.get(missing).url))

    def test_deleting_there_is_the_same_transition(self):
        self.admin_login(self.root)
        with self.assertLogs("security", level="INFO") as logs:
            response = self.client.post(reverse("admin:blog_post_delete", args=[self.post.pk]), {"post": "yes"})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Post.objects.filter(pk=self.post.pk).exists())
        self.assertTrue([line for line in logs.output if '"post.delete"' in line])

    def test_the_shortcut_from_a_number_to_a_page_is_closed(self):
        # It told any staff account the address, so the title, of a draft.
        shortcut = f"/admin/r/{ContentType.objects.get_for_model(Post).pk}/{self.post.pk}/"
        self._staff(self.other_author)
        self.assertEqual(self.client.get(shortcut).status_code, 404)
        self.admin_login(self.root)
        self.assertEqual(self.client.get(shortcut).status_code, 404)
        self.assertContains(self.client.get(self.url), f'href="{self.post.get_absolute_url()}"')

    def test_a_refused_form_still_links_to_the_post(self):
        # The link took the slug from the form; without one the page failed.
        self.admin_login(self.root)
        for slug in ("", "somewhere-else"):
            with self.subTest(slug=slug):
                response = self.client.post(self.url, {"slug": slug, "expected_revision": self.post.revision})
                self.assertContains(response, "This field is required.")
                self.assertContains(response, f'href="{self.post.get_absolute_url()}"')
        self.assertEqual(self.fresh().slug, self.post.slug)

    def test_tags_change_only_with_a_post(self):
        # taggit's own page asked for a staff account and nothing else.
        tag = Tag.objects.create(name="transfers", slug="transfers")
        self.post.tags.add(tag)
        page = reverse("admin:taggit_tag_changelist")
        self._staff(self.editor)
        self.assertEqual(self.client.get(page).status_code, 403)
        self.client.post(f"{page}merge-tags/", {"new_tag_name": "other"})
        self.admin_login(self.root)
        self.assertContains(self.client.get(page), "transfers")
        for address in (f"{tag.pk}/change/", f"{tag.pk}/delete/", "add/"):
            with self.subTest(address=address):
                self.assertEqual(self.client.post(page + address, {"name": "other", "slug": "other"}).status_code, 403)
        self.client.post(page, {"action": "render_tag_form", "_selected_action": tag.pk})
        self.client.post(f"{page}merge-tags/", {"new_tag_name": "other"})
        self.assertEqual(list(Tag.objects.values_list("name", flat=True)), ["transfers"])

    def test_comments_are_not_written_there(self):
        # Whose it is and on which post are read-only: saving one always failed.
        self.admin_login(self.root)
        self.assertEqual(self.client.get(reverse("admin:blog_comment_add")).status_code, 403)
        self.assertEqual(self.client.get(reverse("admin:blog_comment_changelist")).status_code, 200)


class PublicListTests(EditorialBase):

    def test_saved_posts_show_only_what_can_be_opened(self):
        self.set_status("published")
        for user in (self.reader, self.author):
            Bookmark.objects.create(user=user, post=self.post)
        self.set_status("approved")
        for username, seen in (("reader", 0), ("author", 1)):
            self.login(username)
            for page in ("saved_posts", "dashboard"):
                with self.subTest(user=username, page=page):
                    self.assertEqual(len(self.client.get(reverse(page)).context["bookmarks"]), seen)
        self.assertEqual(Bookmark.objects.count(), 2)

    def test_author_and_tag_pages_do_not_tell_names_apart(self):
        self.post.tags.add("secret signing")
        tag = self.post.tags.get()
        for url in (reverse("author_posts", args=["author"]), reverse("author_posts", args=["reader"]),
                    reverse("author_posts", args=["nobody-here"]), reverse("tag_posts", args=[tag.slug]),
                    reverse("tag_posts", args=["no-such-tag"])):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)
        self.set_status("published")
        self.assertEqual(self.client.get(reverse("author_posts", args=["author"])).status_code, 200)
        self.assertEqual(self.client.get(reverse("tag_posts", args=[tag.slug])).status_code, 200)

    @override_settings(BLOG_ALLOW_SELF_APPROVAL=False)
    def test_search_and_related_posts_follow_the_status(self):
        self.set_status("published")
        search = reverse("search") + "?q=Draft"
        self.assertEqual(len(self.client.get(search).context["results"]), 1)
        other = Post.objects.create(title="Another one", author=self.author, category=self.category, content="x",
                                    status="published", is_published=True)
        self.assertIn(self.post, self.client.get(other.get_absolute_url()).context["related_posts"])
        self.set_status("in_review")
        self.assertEqual(len(self.client.get(search).context["results"]), 0)
        self.assertNotIn(self.post, self.client.get(other.get_absolute_url()).context["related_posts"])
