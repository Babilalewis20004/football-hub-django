from django import forms

from .models import Feedback, Subscriber


class FeedbackForm(forms.ModelForm):
    # Bounded here and not in the column, so entries already stored stay valid.
    comment = forms.CharField(
        required=False,
        max_length=4000,
        widget=forms.Textarea(attrs={
            "class": "form-control",
            "rows": 4,
            "placeholder": "Tell us what you think, or how we can improve..."
        }),
    )

    class Meta:
        model = Feedback
        fields = ["rating", "name", "email", "comment"]
        widgets = {
            "name": forms.TextInput(attrs={
                "class": "form-control",
                "placeholder": "Your name (optional)"
            }),
            "email": forms.EmailInput(attrs={
                "class": "form-control",
                "placeholder": "you@example.com (optional)"
            }),
        }


class SubscribeForm(forms.ModelForm):

    def validate_unique(self):
        # The view adds the address with get_or_create, so one that is
        # already subscribed is not an error. Reporting it as invalid would
        # tell anyone who is on the list (TM-07, consolidated Phase 3 F-09).
        pass

    class Meta:
        model = Subscriber
        fields = ["email"]
        widgets = {
            "email": forms.EmailInput(attrs={
                "class": "form-control",
                "placeholder": "Your email",
            }),
        }
