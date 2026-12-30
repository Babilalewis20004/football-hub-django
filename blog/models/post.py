import html

from django.db import IntegrityError, models, transaction
from django.db.models import Q
from django.conf import settings
from django.urls import reverse
from django.utils.text import slugify
from django.utils.html import strip_tags

from taggit.managers import TaggableManager
from django_prose_editor.fields import ProseEditorField
from .category import Category
from blog import permissions
from blog.sanitize import clean_html
from core.media import UploadedImageField

# Fields whose value is what an editor reviews. A change to any of them makes
# the post a new revision, and an approval given to an earlier revision no
# longer counts (TM-05). Tags are a many-to-many and are compared separately
# by blog.workflow.save_edit and the admin.
REVIEWED_FIELDS = (
    "title", "content", "excerpt", "category_id", "featured_image",
    "seo_title", "seo_description",
)

# Written together with a new revision (Post.mark_revised).
REVISION_FIELDS = frozenset({
    "revision", "status", "status_changed_at", "is_approved", "approved_revision",
    "approved_by", "approved_at", "last_edited_by", "updated_at",
})

SLUG_SAVE_ATTEMPTS = 5

# Editor toolbar (django-prose-editor). Everything here is inside the
# blog.sanitize allowlist; links are limited to the same schemes.
EDITOR_EXTENSIONS = {
    "Bold": True, "Italic": True, "Underline": True, "Strike": True,
    "Subscript": True, "Superscript": True, "Code": True,
    "Heading": {"levels": [2, 3, 4]},
    "BulletList": True, "OrderedList": True, "ListItem": True,
    "Blockquote": True, "HorizontalRule": True, "HardBreak": True,
    "Link": {"protocols": ["https", "http", "mailto"], "enableTarget": False},
    # Table needs its parts: without them the editor fails to start.
    "Table": True, "TableRow": True, "TableCell": True, "TableHeader": True,
    "History": True,
}


class PostQuerySet(models.QuerySet):
    """The visibility rule as a query. Lists, search, the sitemap, uploaded
    images and the assistant's index all start from one of these two."""

    def published(self):
        """What every visitor may see."""
        return self.filter(is_published=True)

    def visible_to(self, user):
        """What `user` may open: blog.permissions.can_view_post for many."""
        if permissions.sees_every_post(user):
            return self.all()
        rule = Q(is_published=True)
        if permissions.is_signed_in(user):
            rule |= Q(author_id=user.pk)
        return self.filter(rule)


class Post(models.Model):
    title = models.CharField(max_length=255)
    slug = models.SlugField(unique=True, blank=True, db_index=True)

    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        # PROTECT, not CASCADE: deleting an account or a category must never
        # silently delete published articles (OI-1). Posts are reassigned or
        # deleted deliberately first.
        on_delete=models.PROTECT,
        related_name="posts",
        db_index=True
    )

    category = models.ForeignKey(
        Category,
        on_delete=models.PROTECT,
        related_name="posts",
        db_index=True
    )

    # What the editor can produce is a subset of blog.sanitize's policy;
    # the sanitizer in save() stays the single authority on what is stored
    # (the editor's own sanitize= is off so there is one policy, not two).
    content = ProseEditorField(extensions=EDITOR_EXTENSIONS, sanitize=False)
    featured_image = UploadedImageField(upload_to="posts/", prefix="post", blank=True, null=True)
    excerpt = models.TextField(blank=True)

    tags = TaggableManager(blank=True)

    views = models.PositiveIntegerField(default=0, db_index=True)

    likes = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        related_name="liked_posts",
        blank=True
    )

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Editorial workflow fields
    is_published = models.BooleanField(default=False, db_index=True)
    is_approved = models.BooleanField(default=False, db_index=True)
    status = models.CharField(
        max_length=20,
        choices=[
            ("draft", "Draft"),
            ("in_review", "In Review"),
            ("needs_changes", "Needs Changes"),
            ("approved", "Approved"),
            ("published", "Published"),
        ],
        default="draft",
        db_index=True,
    )
    editor_feedback = models.TextField(blank=True, default="")
    # Set manually whenever `status` transitions (not auto_now — an unrelated
    # content edit must not bump this), so "submitted 5h ago" stays accurate.
    status_changed_at = models.DateTimeField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    telegram_announced_at = models.DateTimeField(null=True, blank=True)

    # Revision-bound approval (TM-05): `revision` goes up whenever a reviewed
    # field changes; an approval records the revision it was given to, and
    # publishing requires approved_revision == revision.
    revision = models.PositiveIntegerField(default=1)
    approved_revision = models.PositiveIntegerField(null=True, blank=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    # Who made the current revision, which that person may not approve
    # (blog.permissions.may_review). Empty when unknown: revisions older than
    # the column, and changes made outside the site and the admin.
    last_edited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    seo_title = models.CharField(max_length=255, blank=True)
    seo_description = models.TextField(blank=True)

    objects = PostQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["views"]),
            models.Index(fields=["author"]),
            models.Index(fields=["is_published"]),
        ]
        constraints = [
            # Visitors go by is_published, the dashboards and transitions by
            # status: the two must never disagree (R-09).
            models.CheckConstraint(
                condition=Q(is_published=True, status="published")
                | (Q(is_published=False) & ~Q(status="published")),
                name="blog_post_published_status",
            ),
        ]
        permissions = [
            ("can_publish_post", "Can publish posts"),
            ("can_feature_post", "Can feature posts"),
            ("can_approve_post", "Can approve posts"),
        ]

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        touched = set(update_fields) if update_fields is not None else None
        fields = REVIEWED_FIELDS if touched is None else [
            f for f in REVIEWED_FIELDS if f in touched or f.removesuffix("_id") in touched
        ]

        if fields:  # none in a transition: it works whatever the text is like
            # `content` is rendered through the sanitized_html filter, and also
            # sanitized here, on every write path - PostForm, the Django admin,
            # management commands, the shell - with the one explicit policy in
            # blog.sanitize. The editor's own filtering runs in the browser and
            # can be bypassed by any hand-made request.
            self.content = clean_html(self.content or "")

            if not self.excerpt and self.content:
                # Plain text: the excerpt is shown autoescaped on cards, so
                # entities the editor writes (&nbsp;, &rsquo;...) must be decoded
                # here or they'd appear literally.
                self.excerpt = " ".join(html.unescape(strip_tags(self.content)).split())[:200]

        with transaction.atomic():
            old = None
            if self.pk:
                # Locked, so two concurrent edits cannot both read revision N
                # and both write N+1 with different content.
                old = (
                    Post.objects.select_for_update()
                    .filter(pk=self.pk)
                    .values("title", "revision", "status", "is_published", *REVIEWED_FIELDS)
                    .first()
                )

            changed = set()
            if old is not None:
                for field in fields:
                    current = getattr(self, field)
                    if field == "featured_image":
                        current = current.name if current else ""
                        before = old[field] or ""
                    else:
                        before = old[field]
                    if current != before:
                        changed.add(field)

                if changed:
                    self.mark_revised(old["revision"])
                    if touched is not None:
                        touched |= REVISION_FIELDS | {"content", "excerpt"}
            elif self._editor is not None:
                self.last_edited_by = self._editor

            title_changed = old is None or old["title"] != self.title

            # Only recompute the slug on creation or when the title actually
            # changed — recomputing on every save let an already-unique slug
            # (e.g. "foo-1") get regenerated on unrelated saves (publish, approve),
            # silently reassigning it if the post it once collided with was
            # later deleted or renamed, breaking existing permalinks.
            if title_changed or not self.slug:
                self.slug = self._free_slug()
                if touched is not None:
                    touched.add("slug")

            if touched is not None:
                kwargs["update_fields"] = sorted(touched)

            # The slug check above and the insert are separate statements, so
            # two posts with the same title saved at the same moment can both
            # pick the same slug; the unique index rejects the second, which
            # then takes the next free one.
            for attempt in range(SLUG_SAVE_ATTEMPTS):
                try:
                    with transaction.atomic():
                        super().save(*args, **kwargs)
                    break
                except IntegrityError:
                    if attempt == SLUG_SAVE_ATTEMPTS - 1 or not (
                        Post.objects.filter(slug=self.slug).exclude(pk=self.pk).exists()
                    ):
                        raise
                    self.slug = self._free_slug()
                    if kwargs.get("update_fields") is not None:
                        kwargs["update_fields"] = sorted(set(kwargs["update_fields"]) | {"slug"})

    # Set by edited_by(), read when a save makes a new revision.
    _editor = None

    def edited_by(self, user):
        """Name the person making the changes about to be saved."""
        self._editor = user
        return self

    def mark_revised(self, previous_revision):
        """This save changes what was reviewed. Bump the revision; an approval
        of the old revision no longer applies, so an approved (unpublished)
        post goes back to review. A published post stays live - only an
        editor with publish and approve rights can edit it - and shows as
        carrying unreviewed changes until another editor approves them."""
        from django.utils import timezone

        self.revision = (previous_revision or self.revision or 1) + 1
        self.last_edited_by = self._editor
        if not self.is_published:
            if self.status == "approved":
                self.status = "in_review"
                self.status_changed_at = timezone.now()
            self.is_approved = False
            self.approved_revision = None
            self.approved_by = None
            self.approved_at = None

    @property
    def has_unreviewed_changes(self):
        return self.is_published and self.approved_revision != self.revision

    def _free_slug(self):
        max_length = self._meta.get_field("slug").max_length
        # slugify() keeps ASCII only, so a title with no Latin letters
        # or digits (e.g. "Мбаппе") comes back empty; the URL patterns
        # use the ASCII <slug:> converter, so fall back to a plain base.
        base_slug = (slugify(self.title) or "post")[:max_length].strip("-") or "post"
        slug = base_slug
        counter = 1
        while Post.objects.filter(slug=slug).exclude(pk=self.pk).exists():
            suffix = f"-{counter}"
            # Long titles used to make slugs longer than the column (OI-5),
            # which PostgreSQL rejects: trim the base so base + suffix fits.
            slug = f"{base_slug[:max_length - len(suffix)].rstrip('-')}{suffix}"
            counter += 1
        return slug

    def __str__(self):
        return self.title

    def get_absolute_url(self):
        return reverse("post_detail", kwargs={"slug": self.slug})
