"""Django admin for the blog (TM-04, TM-05, TM-28; brief A/B).

The admin is a second write path into the same objects as the site, so it
uses the same rules:

* Workflow state (status, approval, publication, revision) is read-only
  here. It changes only through blog.workflow, which binds approvals to a
  revision; the admin cannot flip a post to published.
* Change and delete permission per object come from blog.permissions, the
  predicates the site's views use. A published post's text is editable only
  by an editor who can publish and approve.
* An edit made from a stale form (someone else saved in between) is
  refused rather than silently overwriting the newer revision.
* Only a superuser may set or change a post's author.
"""
from django import forms
from django.contrib import admin
from django.core.exceptions import PermissionDenied

from . import permissions, workflow
from .models import Bookmark, Category, Comment, Post

WORKFLOW_FIELDS = (
    "status", "is_published", "is_approved", "revision", "approved_revision",
    "approved_by", "approved_at", "published_at", "status_changed_at",
    "telegram_announced_at", "editor_feedback", "views",
)


class PostAdminForm(forms.ModelForm):
    expected_revision = forms.IntegerField(widget=forms.HiddenInput, required=False, min_value=1)

    class Meta:
        model = Post
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            self.fields["expected_revision"].initial = self.instance.revision

    def clean(self):
        cleaned = super().clean()
        expected = cleaned.get("expected_revision")
        if self.instance.pk and expected is not None:
            current = Post.objects.filter(pk=self.instance.pk).values_list("revision", flat=True).first()
            if current != expected:
                raise forms.ValidationError(
                    "This post changed since you opened it. Reload the page and review the current version."
                )
        return cleaned


@admin.register(Post)
class PostAdmin(admin.ModelAdmin):
    form = PostAdminForm
    list_display = ("title", "author", "status", "is_published", "revision", "approved_revision", "unreviewed")
    list_filter = ("status", "is_published", "category")
    search_fields = ("title",)
    readonly_fields = WORKFLOW_FIELDS
    raw_id_fields = ("author",)
    actions = ()  # no bulk state changes; bulk delete is re-added below

    @admin.display(boolean=True, description="Unreviewed changes")
    def unreviewed(self, obj):
        return obj.has_unreviewed_changes

    def get_readonly_fields(self, request, obj=None):
        fields = list(super().get_readonly_fields(request, obj))
        if not request.user.is_superuser:
            fields.append("author")
        return fields

    def get_exclude(self, request, obj=None):
        # Hidden on add for non-superusers: the author is the person adding.
        if obj is None and not request.user.is_superuser:
            return ("author",)
        return super().get_exclude(request, obj)

    def get_actions(self, request):
        actions = super().get_actions(request)
        # Django's bulk delete is kept only for users who may delete posts;
        # its own has_delete_permission check is per model, which for posts
        # equals the per-object rule (blog.permissions.can_delete).
        if not permissions.can_delete(request.user, None):
            actions.pop("delete_selected", None)
        return actions

    def has_change_permission(self, request, obj=None):
        if not super().has_change_permission(request, obj):
            return False
        if obj is None:
            return True
        return permissions.can_edit_post(request.user, obj)[0]

    def has_delete_permission(self, request, obj=None):
        return super().has_delete_permission(request, obj) and permissions.can_delete(request.user, obj)

    def render_change_form(self, request, context, *args, **kwargs):
        # The editor's import map is an inline <script>: give it the nonce.
        from js_asset import Media

        if context.get("media") is not None:
            # str() first: the lazy nonce is falsy until something reads it.
            nonce = str(getattr(request, "csp_nonce", ""))
            context["media"] = Media.from_media(context["media"], nonce=nonce)
        return super().render_change_form(request, context, *args, **kwargs)

    def save_model(self, request, obj, form, change):
        # changeform_view already runs in a transaction: the lock taken here
        # holds until the related objects (tags) are saved.
        if change:
            locked = workflow.lock(pk=obj.pk)
            allowed, reason = permissions.can_edit_post(request.user, locked)
            if not allowed:
                raise PermissionDenied(reason)
            expected = form.cleaned_data.get("expected_revision")
            if expected is not None and expected != locked.revision:
                raise PermissionDenied("This post changed since you opened it.")
            request._fh_post_before = (locked.revision, set(locked.tags.names()))
        else:
            if not request.user.is_superuser or not obj.author_id:
                obj.author = request.user
            obj.status = "draft"
            obj.is_published = False
            obj.is_approved = False
        super().save_model(request, obj, form, change)

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        before = getattr(request, "_fh_post_before", None)
        if change and before is not None:
            workflow.after_edit(request.user, form.instance, before[0], before[1], request=request)


@admin.register(Comment)
class CommentAdmin(admin.ModelAdmin):
    list_display = ("id", "post", "user", "created_at")
    search_fields = ("content",)
    raw_id_fields = ("post", "user", "parent")
    readonly_fields = ("post", "user", "parent", "created_at")


@admin.register(Bookmark)
class BookmarkAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "post")
    raw_id_fields = ("user", "post")

    def has_change_permission(self, request, obj=None):
        return False  # a bookmark is the user's own record


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "slug")
    search_fields = ("name",)
