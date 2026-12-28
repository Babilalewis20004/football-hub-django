from django import forms
from django.conf import settings
from django.core.validators import MaxLengthValidator
from taggit.forms import TagWidget

from core.media import clean_image_field

from .models import Post, Comment


def comment_max_chars():
    return int(getattr(settings, "COMMENT_MAX_CHARS", 2000))


class PostForm(forms.ModelForm):
    # The revision the editor opened (blog.workflow): saving over a newer
    # revision is refused with 409 instead of silently overwriting it.
    expected_revision = forms.IntegerField(widget=forms.HiddenInput, required=False, min_value=1)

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

            # CKEditor provides its own widget — do NOT override it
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

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            self.fields["expected_revision"].initial = self.instance.revision

    def clean_featured_image(self):
        # Size, format, dimension and decompression-bomb limits; re-encoded
        # without metadata under a random name (core.media, TM-07).
        return clean_image_field(self.cleaned_data.get("featured_image"), prefix="post")

    # No clean_content(): Post.save() sanitizes the HTML on every write
    # path, this form and the Django admin alike.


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
