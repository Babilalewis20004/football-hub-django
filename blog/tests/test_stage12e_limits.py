"""Stage 12-E, workstreams E3 and E5: bounded lists and writes, refused
requests, private pages, and what the browser may load."""
import re
from unittest import mock

from django.conf import settings
from django.contrib.staticfiles import finders
from django.db import connection
from django.templatetags.static import static
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from blog.admin import PostAdminForm
from blog.forms import PostForm
from blog.models import Post
from blog.sanitize import TooComplex, clean_html
from blog.sitemaps import PostSitemap
from blog.views import posts as post_views
from core import media, ratelimit
from pages.models import Feedback
from users.forms import ProfileUpdateForm

from .test_workflow_security import User, WorkflowBase


class ListBase(WorkflowBase):
    def publish_many(self, count, **fields):
        Post.objects.bulk_create(
            Post(title=f"Match report {n:03}", slug=f"match-report-{n:03}", author=self.author,
                 category=self.category, content=f"<p>Goals {n}</p>", status="published", is_published=True, **fields)
            for n in range(count)
        )


class PagingTests(ListBase):
    def test_public_lists_come_page_by_page(self):
        self.publish_many(14)
        tagged = Post.objects.published()
        for post in tagged:
            post.tags.add("goals")
        for url, size in ((reverse("category_posts", args=[self.category.slug]), 12),
                          (reverse("author_posts", args=["author"]), 12), (reverse("tag_posts", args=["goals"]), 12),
                          (reverse("search") + "?q=match", 10)):
            with self.subTest(url=url):
                response = self.client.get(url)
                page = response.context.get("posts") or response.context["results"]
                self.assertEqual((len(page), page.paginator.count), (size, 14))
                following = re.search(r'href="(\?[^"]*page=2[^"]*)"', response.content.decode()).group(1)
                response = self.client.get(url.split("?")[0] + following.replace("&amp;", "&"))
                page = response.context.get("posts") or response.context["results"]
                self.assertEqual((page.number, len(page)), (2, 14 - size))

    def test_a_page_that_is_none_shows_the_first_or_the_last(self):
        self.publish_many(14)
        url = reverse("category_posts", args=[self.category.slug])
        for asked, shown in (("abc", 1), ("", 1), ("999", 2), ("-1", 2), ("1e3", 1)):
            with self.subTest(asked=asked):
                self.assertEqual(self.client.get(url, {"page": asked}).context["posts"].number, shown)

    def test_the_two_lists_of_the_dashboard_turn_separately(self):
        self.publish_many(14)
        self.login("author")
        response = self.client.get(reverse("dashboard"), {"saved": "3", "posts": "1"})
        self.assertIn('href="?saved=3&amp;posts=2"', response.content.decode())

    def test_a_dashboard_column_is_limited_and_says_so(self):
        limit = post_views.BOARD_COLUMN_LIMIT
        Post.objects.bulk_create(
            Post(title=f"Idea {n:03}", slug=f"idea-{n:03}", author=self.author, category=self.category, content="x")
            for n in range(limit + 4)
        )
        for user, page in (("editor", "editor_dashboard"), ("author", "author_dashboard")):
            self.login(user)
            with self.subTest(page=page):
                response = self.client.get(reverse(page))
                column = response.context["drafts"]
                self.assertEqual((len(column["posts"]), column["total"], column["more"]), (limit, limit + 5, 5))
                self.assertContains(response, "5 more")
                self.assertEqual(response.context["counts"]["draft"], limit + 5)
                found = self.client.get(reverse(page), {"q": "Idea 002"}).context["drafts"]
                self.assertEqual([p.title for p in found["posts"]], ["Idea 002"])

    def test_the_sitemap_grows_by_pages(self):
        self.publish_many(5)
        with mock.patch.object(PostSitemap, "limit", 2):
            index = self.client.get(reverse("sitemap")).content.decode()
            section = reverse("sitemap_section", args=["posts"])
            self.assertIn(f"{section}?p=3<", index)
            self.assertNotIn("?p=4", index)
            page = self.client.get(section, {"p": 3}).content.decode()
        self.assertEqual(page.count("<loc>"), 1)
        self.assertNotIn(self.post.slug, page)
        self.assertEqual(self.client.get(reverse("sitemap_section", args=["users"])).status_code, 404)


class ReaderWriteTests(ListBase):
    """Reading and clicking cost a bounded number of writes."""

    def setUp(self):
        super().setUp()
        Post.objects.filter(pk=self.post.pk).update(status="published", is_published=True, approved_revision=1)
        self.url = self.fresh().get_absolute_url()
        self.client.logout()
        # The counters live in the shared cache, which outlives a test's database.
        for reader in ("ip:127.0.0.1", f"user:{self.reader.pk}"):
            ratelimit.reset("post_view", f"{self.post.pk}|{reader}", window=post_views.VIEW_WINDOW_SECONDS)
        ratelimit.reset("engagement", self.reader.pk, window=60)

    def views(self):
        return self.fresh().views

    def test_reloading_is_one_view(self):
        for _ in range(3):
            self.client.get(self.url)
        self.assertEqual(self.views(), 1)
        self.client.head(self.url)
        self.login("reader")
        self.client.get(self.url)
        self.client.get(self.url)
        self.assertEqual(self.views(), 2)

    def test_a_preview_or_a_comment_is_not_a_view(self):
        self.login("reader")
        self.client.post(self.url, {"content": "Nice"})
        self.assertEqual(self.views(), 0)
        Post.objects.filter(pk=self.post.pk).update(status="draft", is_published=False)
        self.login("author")
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.assertEqual(self.views(), 0)

    @override_settings(ENGAGEMENT_RATE_LIMIT_PER_MINUTE=3)
    def test_clicking_is_limited(self):
        self.login("reader")
        like, bookmark = (reverse(name, args=[self.post.slug]) for name in ("like_post", "bookmark_post"))
        self.assertEqual([self.client.post(url).status_code for url in (like, bookmark, like)], [200] * 3)
        response = self.client.post(like)
        self.assertEqual((response.status_code, response["Retry-After"]), (429, "60"))
        self.assertEqual(self.post.likes.count(), 0)

    def test_popularity_does_not_make_the_page_dearer(self):
        def queries():
            with CaptureQueriesContext(connection) as captured:
                self.assertEqual(self.client.get(self.url).status_code, 200)
            return len(captured)

        self.login("reader")
        self.client.get(self.url)
        before = queries()
        self.post.likes.set(User.objects.bulk_create(User(username=f"fan{n}") for n in range(30)))
        self.assertEqual(queries(), before)
        self.assertContains(self.client.get(self.url), "30")


class RefusedRequestTests(TestCase):
    def test_nul_characters_are_a_bad_request(self):
        # PostgreSQL text holds none: each of these used to be a 500 (N-28).
        for url in ("/search/?q=%00", "/search/?q=a%00b", "/author/%00/", "/?utm=%00", "/post/x/?cpage=%00"):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 400)

    @override_settings(MAX_REQUEST_BYTES=100)
    def test_too_large_a_body_is_refused_unread(self):
        for path in (reverse("feedback"), reverse("login"), reverse("csp_report")):
            with self.subTest(path=path):
                response = self.client.post(path, data="x" * 101, content_type="application/x-www-form-urlencoded")
                self.assertEqual(response.status_code, 413)

    def test_a_body_of_unknown_size_is_refused(self):
        response = self.client.post(reverse("login"), headers={"transfer-encoding": "chunked"})
        self.assertEqual(response.status_code, 411)

    def test_a_size_that_is_no_number_is_a_bad_request(self):
        self.assertEqual(self.client.get("/", CONTENT_LENGTH="many").status_code, 400)

    def test_the_limit_leaves_room_for_an_upload(self):
        largest_image = media._limits()[0]
        self.assertGreater(settings.MAX_REQUEST_BYTES, largest_image + 1024 * 1024)


class WrittenTextTests(TestCase):
    """N-35: texts that anybody may send had no longest length."""

    def test_a_profile_text(self):
        user = User.objects.create_user("writer-of-much", password="Synthetic-Pass-4821!")
        for length, accepted in ((2000, True), (2001, False)):
            form = ProfileUpdateForm({"bio": "x" * length, "favorite_team": ""}, instance=user)
            self.assertEqual(form.is_valid(), accepted, form.errors)
        self.assertEqual(list(form.errors), ["bio"])

    def test_a_feedback_text(self):
        response = self.client.post(reverse("feedback"), {"rating": "5", "comment": "x" * 4001})
        self.assertEqual(response.status_code, 200)
        self.assertIn("comment", response.context["form"].errors)
        self.assertFalse(Feedback.objects.exists())

    def test_a_long_full_name_fits_the_feedback(self):
        # Together longer than the column: this was a 500 (V-23).
        self.client.force_login(User.objects.create_user("long-name", first_name="F" * 150, last_name="L" * 150))
        self.assertRedirects(self.client.post(reverse("feedback"), {"rating": "5"}), reverse("feedback"))
        self.assertEqual(Feedback.objects.get().name, "F" * 150)

    def test_tags_are_few_and_short(self):
        # taggit's field checks neither; a long one was a 500 (V-23).
        for tags, accepted in (
            (", ".join(f"tag {n}" for n in range(30)), True),
            (", ".join(f"tag {n}" for n in range(31)), False),
            ("x" * 80, True),
            ("x" * 81, False),
            ("\u3392" * 30, False),  # each is "mhz" in the tag's address
        ):
            for form in (PostForm({"tags": tags}), PostAdminForm({"tags": tags})):
                with self.subTest(tags=ascii(tags[:12]), form=type(form).__name__):
                    self.assertEqual("tags" not in form.errors, accepted)
        with mock.patch("blog.forms.Tag.slugify", side_effect=AssertionError):  # slow for a long one (V-26)
            self.assertIn("tags", PostForm({"tags": "\ufdfa" * 5000}).errors)


class ArticleTextTests(WorkflowBase):
    """V-26: what cleaning the text of an article costs has a limit."""

    def test_what_costs_far_more_than_its_length_is_refused(self):
        for name, text in (
            ("length", "x" * 200_001),
            ("elements", "<p>x" * 10_001),
            ("stray ends", "</p>" * 10_001),
            ("depth", "<div>" * 101 + "x"),
            # 40 KB; it took more than 1 GB of memory.
            ("formatting", "<p>" + "".join(f"<b x={n}>" for n in range(3000)) + "<p>x" * 3000),
        ):
            for form in (PostForm({"content": text}), PostAdminForm({"content": text})):
                with self.subTest(name, form=type(form).__name__):
                    self.assertIn("content", form.errors)
        for field in ("excerpt", "seo_description"):
            for length, accepted in ((2000, True), (2001, False)):
                self.assertEqual(field not in PostForm({field: "x" * length}).errors, accepted, field)

    def test_a_long_article_is_accepted_and_stays_as_it_is(self):
        row = '<tr>' + '<td colspan="1" rowspan="1"><p>Arsenal</p></td>' * 6 + '</tr>'
        for name, text in (("a season", f"<table><tbody>{row * 380}</tbody></table>"),
                           ("a long text", ("<p>" + "goal " * 40 + "<strong>Saka</strong></p>") * 800),
                           ("a deep list", "<ul><li>" * 50 + "x" + "</li></ul>" * 50)):
            with self.subTest(name):
                self.assertNotIn("content", PostForm({"content": text}).errors)
                self.assertEqual(clean_html(text), text)

    def test_open_formatting_is_not_repeated_without_end(self):
        cleaned = clean_html("<p>" + "".join(f"<b x={n}>" for n in range(90)) + "<p>x" * 90)
        self.assertEqual(cleaned.count("<b>"), 90 + 3 * 90)

    def test_a_text_that_got_in_another_way(self):
        text = "<div>" * 101 + "x"
        self.post.content = text
        with self.assertRaises(TooComplex):
            self.post.save()
        Post.objects.filter(pk=self.post.pk).update(content=text, status="published", is_published=True)
        self.assertContains(self.client.get(self.fresh().get_absolute_url()), "This article is too complex to be shown.")
        # An editor can still take it down.
        self.login("editor")
        self.client.post(reverse("post_unpublish", args=[self.post.slug]), {"expected_revision": self.post.revision})
        self.assertEqual((self.fresh().is_published, self.post.content), (False, text))


class PrivatePageTests(WorkflowBase):
    def test_what_a_signed_in_visitor_gets_is_not_stored(self):
        self.client.logout()
        self.assertNotIn("Cache-Control", self.client.get(reverse("home")))
        self.login("author")
        for url in (reverse("home"), reverse("dashboard"), self.post.get_absolute_url(),
                    reverse("author_dashboard_partial"), "/no-such-page/"):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response["Cache-Control"], "private, no-store")
                self.assertIn("Cookie", response["Vary"])
        response = self.client.post(reverse("logout"))
        self.assertIn("no-store", response["Cache-Control"])


class BrowserAssetTests(TestCase):
    """R-34: files from public CDNs are pinned to a version and a hash."""

    def test_the_icon_exists(self):  # R-36
        self.assertIsNotNone(finders.find("favicon.svg"))
        self.assertContains(self.client.get(reverse("home")), 'rel="icon"')
        self.assertRedirects(self.client.get("/favicon.ico"), static("favicon.svg"), fetch_redirect_response=False)

    def test_every_file_from_another_host_is_pinned(self):
        page = self.client.get(reverse("home")).content.decode()
        tags = re.findall(r"<(?:script|link)\b[^>]*https://[^>]*>", page)
        tags = [tag for tag in tags if 'rel="canonical"' not in tag]
        self.assertEqual(len(tags), 4)
        for tag in tags:
            with self.subTest(tag=tag):
                self.assertRegex(tag, r'integrity="sha384-[A-Za-z0-9+/]{64}"')
                self.assertIn('crossorigin="anonymous"', tag)
                self.assertRegex(tag, r"@\d+\.\d+\.\d+/")
                if tag.startswith("<script"):
                    self.assertRegex(tag, r'nonce="[^"]{16,}"')

    def test_the_policy_names_files_and_no_host(self):
        directives = _policy()
        page = self.client.get(reverse("home")).content.decode()
        self.assertFalse([source for source in directives["script-src"] if "://" in str(source)])
        for sheet in re.findall(r'href="(https://[^"]+\.css)"', page):
            self.assertIn(sheet, directives["style-src"])
        for name in ("style-src", "font-src"):
            for source in directives[name]:
                if "://" in str(source):
                    self.assertRegex(str(source), r"@\d+\.\d+\.\d+/")


def _policy():
    policy = getattr(settings, "CONTENT_SECURITY_POLICY", None) or settings.CONTENT_SECURITY_POLICY_REPORT_ONLY
    return policy["DIRECTIVES"]


class HtmxTests(SimpleTestCase):
    def test_htmx_runs_without_eval_and_keeps_no_copies(self):
        from django.template.loader import get_template

        source = get_template("base.html").template.source
        for option in ('"allowEval": false', '"selfRequestsOnly": true', '"historyCacheSize": 0'):
            self.assertIn(option, source)
