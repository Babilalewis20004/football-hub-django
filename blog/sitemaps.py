from django.contrib.sitemaps import Sitemap
from django.db.models import Max
from django.urls import reverse

from .models import Category, Post

# Addresses per page. The index at /sitemap.xml links to every page, so a
# growing site makes more of them instead of one ever larger answer (N-05).
SITEMAP_PAGE_SIZE = 500


class PostSitemap(Sitemap):
    changefreq = "weekly"
    priority = 0.8
    limit = SITEMAP_PAGE_SIZE

    def items(self):
        return Post.objects.published().only("slug", "updated_at").order_by("-created_at", "-id")

    def lastmod(self, post):
        return post.updated_at

    def get_latest_lastmod(self):
        # Django's own loads every item to find the newest.
        return Post.objects.published().aggregate(latest=Max("updated_at"))["latest"]


class CategorySitemap(Sitemap):
    changefreq = "weekly"
    priority = 0.5
    limit = SITEMAP_PAGE_SIZE

    def items(self):
        return Category.objects.all()

    def location(self, category):
        return reverse("category_posts", kwargs={"slug": category.slug})


class StaticViewSitemap(Sitemap):
    changefreq = "monthly"
    priority = 0.3

    def items(self):
        return [
            "home",
            "about_us",
            "contact_us",
            "privacy_policy",
            "terms_of_use",
            "cookies",
            "careers",
        ]

    def location(self, name):
        return reverse(name)
