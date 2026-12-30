"""Stage 12-E, workstream E3: who gets an uploaded image.

Files are looked up before they are sent (blog/views/media.py). What nginx
does with X-Accel-Redirect is checked against a running stack, not here.
"""
import io
import shutil
import tempfile
from pathlib import Path

from django.core.management import call_command
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from PIL import Image

from blog.models import Post

from .test_workflow_security import PASSWORD, User, WorkflowBase

PUBLIC = "public, max-age=300"
PRIVATE = "private, no-store"


def png(colour="red"):
    out = io.BytesIO()
    Image.new("RGB", (4, 4), colour).save(out, format="PNG")
    return out.getvalue()


class MediaBase(WorkflowBase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        override = override_settings(MEDIA_ROOT=str(self.root))
        override.enable()
        self.addCleanup(override.disable)
        super().setUp()
        self.name = self.store("posts/post-1.png")
        Post.objects.filter(pk=self.post.pk).update(featured_image=self.name)
        self.client.logout()

    def store(self, name, data=None):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data or png())
        return name

    def set_status(self, status):
        Post.objects.filter(pk=self.post.pk).update(status=status, is_published=status == "published")

    def get(self, name=None, user=None, **extra):
        self.client.logout()
        if user:
            self.login(user)
        return self.client.get(f"/media/{name or self.name}", **extra)

    def assertHidden(self, response):
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("X-Accel-Redirect", response)


class VisibilityTests(MediaBase):
    def test_a_drafts_picture_is_for_those_who_may_open_the_draft(self):
        for user, status in {None: 404, "reader": 404, "other_author": 404, "author": 200, "editor": 200}.items():
            with self.subTest(user=user):
                response = self.get(user=user)
                self.assertEqual(response.status_code, status)
                if status == 200:
                    self.assertEqual(response["Cache-Control"], PRIVATE)
                    self.assertEqual(response.content, png())

    def test_the_answer_follows_the_post(self):
        for status, expected in (("in_review", 404), ("approved", 404), ("published", 200), ("approved", 404)):
            self.set_status(status)
            with self.subTest(status=status):
                self.assertEqual(self.get().status_code, expected)

    def test_a_published_picture_is_public_and_leaves_the_session_alone(self):
        self.set_status("published")
        for user in (None, "reader"):
            with self.subTest(user=user):
                response = self.get(user=user)
                self.assertEqual((response.status_code, response["Cache-Control"]), (200, PUBLIC))
                self.assertEqual(response["Content-Type"], "image/png")
                self.assertIn("sandbox", response["Content-Security-Policy"])
                self.assertEqual(response["X-Content-Type-Options"], "nosniff")
                self.assertFalse(response.cookies)
                self.assertNotIn("Cookie", response.get("Vary", ""))
        with CaptureQueriesContext(connection) as queries:
            self.client.get(f"/media/{self.name}")
        self.assertFalse([q for q in queries.captured_queries if "django_session" in q["sql"]])

    def test_a_replaced_picture_is_no_longer_served(self):
        self.set_status("published")
        Post.objects.filter(pk=self.post.pk).update(featured_image=self.store("posts/post-2.png"))
        for user in (None, "author", "editor"):
            with self.subTest(user=user):
                self.assertHidden(self.get(user=user))
        self.assertTrue((self.root / self.name).exists())  # kept, only not given out
        self.assertEqual(self.get("posts/post-2.png").status_code, 200)

    def test_the_picture_of_a_deleted_post_is_no_longer_served(self):
        self.set_status("published")
        self.post.delete()
        self.assertHidden(self.get(user="editor"))

    def test_a_picture_shared_with_a_published_post_is_public(self):
        other = Post.objects.create(title="The other article", author=self.other_author, category=self.category,
                                    content="x", status="published", is_published=True, featured_image=self.name)
        self.assertEqual(self.get()["Cache-Control"], PUBLIC)
        Post.objects.filter(pk=other.pk).update(status="approved", is_published=False)
        self.assertHidden(self.get(user="reader"))
        self.assertEqual(self.get(user="author").status_code, 200)

    def test_an_image_inside_the_text_follows_the_post_too(self):
        name = self.store("posts/line up.png")
        Post.objects.filter(pk=self.post.pk).update(content='<p><img src="/media/posts/line%20up.png"></p>')
        self.assertHidden(self.get(name, user="reader"))
        self.assertEqual(self.get(name, user="author")["Cache-Control"], PRIVATE)
        self.set_status("published")
        self.assertEqual(self.get(name)["Cache-Control"], PUBLIC)

    def test_an_avatar_is_public_while_it_is_in_use(self):
        name = self.store("avatars/avatar-1.png")
        self.assertHidden(self.get(name))
        self.author.avatar = name
        self.author.save(update_fields=["avatar"])
        self.assertEqual(self.get(name)["Cache-Control"], PUBLIC)


class RequestTests(MediaBase):
    def setUp(self):
        super().setUp()
        self.set_status("published")

    def test_names_that_are_not_an_image_below_media_root(self):
        self.store("posts/page.html", b"<script>alert(1)</script>")
        self.store("posts/drawing.svg", b"<svg/>")
        (self.root.parent / "outside.png").write_bytes(png())
        self.addCleanup((self.root.parent / "outside.png").unlink)
        for name in ("posts/page.html", "posts/drawing.svg", "posts/missing.png", "posts/", "../outside.png",
                     "posts/../../outside.png", "posts/../posts/post-1.png", "posts//post-1.png",
                     "posts\\post-1.png", "/etc/passwd"):
            for user in (None, "editor"):
                with self.subTest(name=name, user=user):
                    self.assertHidden(self.get(name, user=user))

    def test_methods(self):
        self.assertEqual(self.client.head(f"/media/{self.name}").status_code, 200)
        self.assertEqual(self.client.post(f"/media/{self.name}").status_code, 405)

    def test_an_unchanged_copy_is_confirmed_without_sending_it(self):
        modified = self.get()["Last-Modified"]
        response = self.get(headers={"if-modified-since": modified})
        self.assertEqual((response.status_code, response.content), (304, b""))
        self.assertEqual(response["Cache-Control"], PUBLIC)

    @override_settings(MEDIA_ACCEL_REDIRECT="/protected-media/")
    def test_behind_nginx_only_the_decision_is_sent(self):
        name = self.store("posts/line up.png")
        Post.objects.filter(pk=self.post.pk).update(featured_image=name)
        response = self.get("posts/line%20up.png")
        self.assertEqual((response.status_code, response.content), (200, b""))
        self.assertEqual(response["X-Accel-Redirect"], "/protected-media/posts/line%20up.png")
        self.assertEqual(response["Cache-Control"], PUBLIC)
        self.set_status("draft")
        self.assertHidden(self.get("posts/line%20up.png"))
        response = self.get("posts/line%20up.png", user="author")
        self.assertEqual((response["X-Accel-Redirect"], response["Cache-Control"]),
                         ("/protected-media/posts/line%20up.png", PRIVATE))

    def test_the_addresses_the_site_uses_are_these(self):
        self.assertEqual(self.fresh().featured_image.url, reverse("media", kwargs={"name": self.name}))


class UploadTests(MediaBase):
    """An upload through the site and one through the admin end up alike."""

    def upload(self):
        out = io.BytesIO()
        Image.new("RGB", (4, 4), "blue").save(out, format="JPEG", comment=b"SecretNote")
        self.assertIn(b"SecretNote", out.getvalue())
        out.seek(0)
        out.name = "holiday.png"
        return out

    def data(self, **extra):
        post = self.fresh()
        return {"title": post.title, "slug": post.slug, "author": post.author_id, "category": post.category_id,
                "content": post.content, "tags": "", "expected_revision": post.revision,
                "featured_image": self.upload(), **extra}

    def assertStoredClean(self, response):
        self.assertEqual(response.status_code, 302)
        picture = self.fresh().featured_image
        self.assertRegex(picture.name, r"^posts/post-[0-9a-f]{32}\.jpg$")
        with picture.open() as stored:
            self.assertNotIn(b"SecretNote", stored.read())

    def test_through_the_site(self):
        self.login("editor")
        self.assertStoredClean(self.client.post(reverse("post_update", args=[self.post.slug]), self.data()))

    def test_through_the_admin(self):
        self.admin_login(User.objects.create_superuser("root", "root@test.com", PASSWORD))
        self.assertStoredClean(self.client.post(reverse("admin:blog_post_change", args=[self.post.pk]), self.data()))
        # Not an image: a form error, and the stored picture stays.
        before = self.fresh().featured_image.name
        bad = io.BytesIO(b"<svg onload=alert(1)>")
        bad.name = "x.png"
        response = self.client.post(reverse("admin:blog_post_change", args=[self.post.pk]),
                                    self.data(featured_image=bad))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.fresh().featured_image.name, before)


class MediaReportTests(MediaBase):
    def test_counts_and_names_but_changes_nothing(self):
        self.store("posts/orphan.png")
        self.store("notes.txt", b"x")
        files = sorted(p for p in self.root.rglob("*") if p.is_file())
        out = io.StringIO()
        call_command("media_report", "--list", stdout=out)
        self.assertEqual(out.getvalue().split("\n"), [
            "public: 0", "limited: 1", "  posts/post-1.png", "unused: 1", "  posts/orphan.png",
            "not an image: 1", "  notes.txt", "",
        ])
        self.assertEqual(sorted(p for p in self.root.rglob("*") if p.is_file()), files)
        self.set_status("published")
        out = io.StringIO()
        call_command("media_report", stdout=out)
        self.assertIn("public: 1\nlimited: 0\nunused: 1", out.getvalue())
