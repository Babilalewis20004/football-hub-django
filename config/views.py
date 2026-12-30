import json
import logging
from urllib.parse import urlsplit

from django.http import Http404, HttpResponse, HttpResponseRedirect
from django.templatetags.static import static
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST, require_GET

from users.security import get_client_ip

logger = logging.getLogger("csp")

# A genuine violation report is a few hundred bytes to ~2 KB.
CSP_REPORT_MAX_BYTES = 16 * 1024
# The Reporting API may send several violations in one request.
CSP_REPORT_MAX_VIOLATIONS = 5
CSP_REPORT_VALUE_LENGTH = 200

# What is logged of a violation, under either format's field name: the parts
# that show which rule to change. Script samples, the policy, the referrer
# and anything unexpected are left out.
CSP_REPORT_FIELDS = (
    ("directive", ("effective-directive", "effectiveDirective", "violated-directive")),
    ("blocked", ("blocked-uri", "blockedURL")),
    ("document", ("document-uri", "documentURL")),
    ("source", ("source-file", "sourceFile")),
    ("line", ("line-number", "lineNumber")),
    ("disposition", ("disposition",)),
)


def _violations(report):
    """The violation objects of a decoded report: {"csp-report": {...}}
    (report-uri) or [{"type": "csp-violation", "body": {...}}] (Reporting
    API). Empty for every other JSON value."""
    entries = report if isinstance(report, list) else [report]
    found = []
    for entry in entries[:CSP_REPORT_MAX_VIOLATIONS]:
        if not isinstance(entry, dict):
            continue
        body = entry.get("csp-report")
        if body is None and entry.get("type") == "csp-violation":
            body = entry.get("body")
        if isinstance(body, dict):
            found.append(body)
    return found


def _report_value(value):
    """One reported value as short text, or None. A URL loses its query,
    fragment and credentials, which can be private; keywords such as
    "inline" stay as they are."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    text = str(value)[:CSP_REPORT_MAX_BYTES]
    if "://" in text:
        try:
            parts = urlsplit(text)
            text = f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}{parts.path}"
        except ValueError:
            return None
    elif text[:5].lower() == "data:":
        text = "data:"
    return text.partition("?")[0].partition("#")[0][:CSP_REPORT_VALUE_LENGTH]


def _summary(violation):
    summary = {}
    for label, names in CSP_REPORT_FIELDS:
        for name in names:
            value = _report_value(violation.get(name))
            if value:
                summary[label] = value
                break
    return summary


@csrf_exempt
@require_POST
def csp_report_view(request):
    """
    Collects Content-Security-Policy violation reports, enforced or
    report-only.

    Browsers POST these without a CSRF token, so this endpoint has to be
    exempt from CSRF protection, and anyone can post anything here: a report
    is logged as the few fields above (see logs/csp_violations.log), never
    as the body that was received. Reviewing that log is how violations get
    turned into policy fixes.
    """
    # Refuse anything bigger than a real report rather than reading it.
    try:
        length = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = 0
    if length > CSP_REPORT_MAX_BYTES:
        return HttpResponse(status=413)
    body = request.read(CSP_REPORT_MAX_BYTES + 1)
    if len(body) > CSP_REPORT_MAX_BYTES:
        return HttpResponse(status=413)

    try:
        summaries = [_summary(violation) for violation in _violations(json.loads(body.decode("utf-8")))]
    except (ValueError, RecursionError):
        # ValueError covers bad UTF-8, bad JSON and over-long numbers; 16 KiB
        # of nested brackets ends in RecursionError (FR-03).
        summaries = []
    summaries = [summary for summary in summaries if summary]
    if not summaries:
        logger.warning("Ignored a CSP report that is not one, from %s", get_client_ip(request))
    for summary in summaries:
        logger.info("CSP violation: %s", json.dumps(summary))
    return HttpResponse(status=204)


def not_found(request, **kwargs):
    """For an address that a package brings along and nobody may use."""
    raise Http404


@require_GET
def favicon(request):
    """Where a browser looks on pages that name no icon, such as the admin's."""
    return HttpResponseRedirect(static("favicon.svg"))


@require_GET
def robots_txt(request):
    """
    Points crawlers at the sitemap and steers them away from account,
    dashboard, chat and admin paths that carry no SEO value and are
    already login-gated.
    """
    lines = [
        "User-agent: *",
        "Disallow: /admin/",
        "Disallow: /dashboard/",
        "Disallow: /saved/",
        "Disallow: /post/create/",
        "Disallow: /search/",
        "Disallow: /users/",
        "Disallow: /login/",
        "Disallow: /logout/",
        "Disallow: /password-reset/",
        "Disallow: /chat/",
        "Disallow: /csp-report/",
        "",
        f"Sitemap: {request.scheme}://{request.get_host()}/sitemap.xml",
    ]
    return HttpResponse("\n".join(lines), content_type="text/plain")
