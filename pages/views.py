from django.contrib import messages
from django.shortcuts import redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView

from core import ratelimit
from core.security_events import DENIED, emit
from users.security import get_client_ip

from .forms import FeedbackForm, SubscribeForm
from .models import Subscriber

RATE_WINDOW = 3600


def _limit(name, default):
    from django.conf import settings

    return int(getattr(settings, name, default))


class PrivacyPolicyView(TemplateView):
    template_name = 'pages/privacy_policy.html'


class TermsOfUseView(TemplateView):
    template_name = 'pages/terms_of_use.html'


class AboutUsView(TemplateView):
    template_name = 'pages/about_us.html'


class CookiesView(TemplateView):
    template_name = 'pages/cookies.html'


class CareersView(TemplateView):
    template_name = 'pages/careers.html'


class ContactUsView(TemplateView):
    template_name = 'pages/contact_us.html'


def feedback_view(request):
    if request.method == 'POST':
        form = FeedbackForm(request.POST)
        if ratelimit.exceeded("feedback", get_client_ip(request),
                              limit=_limit("FEEDBACK_RATE_LIMIT_PER_HOUR", 10), window=RATE_WINDOW):
            emit("request.rate_limited", DENIED, request=request, scope="feedback")
            messages.error(request, "Too many messages from your network. Please try again later.")
            return render(request, 'pages/feedback.html', {'form': form}, status=429)
        if form.is_valid():
            feedback = form.save(commit=False)
            if request.user.is_authenticated:
                feedback.user = request.user
                feedback.name = feedback.name or request.user.get_full_name() or request.user.get_username()
                feedback.email = feedback.email or request.user.email
            feedback.save()
            messages.success(request, "Thanks for your feedback! We appreciate you taking the time to help us improve.")
            return redirect('feedback')
    else:
        form = FeedbackForm()

    return render(request, 'pages/feedback.html', {'form': form})


@require_POST
def subscribe_view(request):
    form = SubscribeForm(request.POST)

    if ratelimit.exceeded("subscribe", get_client_ip(request),
                          limit=_limit("SUBSCRIBE_RATE_LIMIT_PER_HOUR", 5), window=RATE_WINDOW):
        emit("request.rate_limited", DENIED, request=request, scope="subscribe")
        messages.error(request, "Too many attempts. Please try again later.")
    elif form.is_valid():
        Subscriber.objects.get_or_create(email=form.cleaned_data['email'])
        # One message whether or not the address was already on the list,
        # so the form cannot be used to test who subscribes (TM-07).
        messages.success(request, "Thanks! If that address isn't on the list yet, it is now.")
    else:
        messages.error(request, "Please enter a valid email address.")

    next_url = request.POST.get('next')
    if next_url and url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(next_url)
    return redirect('home')
