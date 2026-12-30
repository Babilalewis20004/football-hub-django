from django import forms
from django.conf import settings
from django.core.validators import MaxLengthValidator
from taggit.forms import TagWidget
from taggit.models import Tag

from .models import Post, Comment
from .sanitize import TooComplex, clean_html

# Characters, tags of the HTML included.
TEXT_LIMITS = {"content": 200_000, "excerpt": 2_000, "seo_description": 2_000}
MAX_TAGS = 30  # of one post
# The column holds 100; a slug may need room for a number at its end.
TAG_MAX_CHARS = 80


def comment_max_chars():
    return int(getattr(settings, "COMMENT_MAX_CHARS", 2000))


class PostFormMixin(forms.Form):
    """What the site's form for a post and the admin's have in common."""

    # The revision this form was opened at. Every form that saves an existing
    # post has to send it: blog.workflow refuses to write over a newer one.
    expected_revision = forms.IntegerField(widget=forms.HiddenInput, required=False, min_value=1)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["expected_revision"].required = True
            self.fields["expected_revision"].initial = self.instance.revision
        for name, limit in TEXT_LIMITS.items():
            if name in self.fields:  # the admin's form leaves out what is only shown
                self.fields[name].validators.append(MaxLengthValidator(limit))

    def clean_content(self):
        """Post.save() cleans the text whichever way it comes in. Here the
        author learns why a text is refused."""
        try:
            return clean_html(self.cleaned_data["content"])
        except TooComplex as error:
            raise forms.ValidationError(str(error)) from error

    def clean_tags(self):
        """taggit's field checks neither, and a name or a slug longer than its
        column was an error 500 (V-23)."""
        tags = self.cleaned_data["tags"] or []
        if len(tags) > MAX_TAGS:
            raise forms.ValidationError(f"A post can have at most {MAX_TAGS} tags.")
        # Its own length first: making the address of a very long one takes seconds.
        if any(len(tag) > TAG_MAX_CHARS or len(Tag().slugify(tag)) > TAG_MAX_CHARS for tag in tags):
            raise forms.ValidationError(f"A tag can have at most {TAG_MAX_CHARS} characters. Put commas between tags.")
        return tags


class PostForm(PostFormMixin, forms.ModelForm):
    class Meta:
        model = Post
        fields = [
            "title",
            "category",
            "content",
            "excerpt",
            "featured_image",
            "tags",
            "seo_title",
            "seo_description",
        ]

        widgets = {
            "title": forms.TextInput(attrs={
                "class": "form-control",
                "placeholder": "Enter post title"
            }),

            "category": forms.Select(attrs={
                "class": "form-select"
            }),

            # "content" keeps the widget of its own field, the editor.
            "excerpt": forms.Textarea(attrs={
                "class": "form-control",
                "rows": 3,
                "placeholder": "Short summary of the post"
            }),

            "featured_image": forms.ClearableFileInput(attrs={
                "class": "form-control"
            }),

            "tags": TagWidget(attrs={
                "class": "form-control",
                "placeholder": "Comma-separated tags"
            }),

            "seo_title": forms.TextInput(attrs={
                "class": "form-control",
                "placeholder": "SEO title (optional)"
            }),

            "seo_description": forms.Textarea(attrs={
                "class": "form-control",
                "rows": 3,
                "placeholder": "SEO description (optional)"
            }),
        }

    def clean_title(self):
        title = self.cleaned_data.get("title")
        if len(title) < 5:
            raise forms.ValidationError("Title must be at least 5 characters long.")
        return title

    # No clean_featured_image(): the model's field checks and re-encodes
    # uploads (core.media).


class CommentForm(forms.ModelForm):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        limit = comment_max_chars()
        self.fields["content"].max_length = limit
        self.fields["content"].validators.append(MaxLengthValidator(limit))
        self.fields["content"].widget.attrs["maxlength"] = str(limit)

    def clean_content(self):
        content = (self.cleaned_data.get("content") or "").strip()
        if not content:
            raise forms.ValidationError("Write something before posting.")
        return content

    class Meta:
        model = Comment
        fields = ["content"]
        widgets = {
            "content": forms.Textarea(attrs={
                "class": "form-control ig-comment-input",
                "rows": 1,
                "placeholder": "Add a comment..."
            })
        }
