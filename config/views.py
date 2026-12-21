import json
import logging

from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST, require_GET

logger = logging.getLogger("csp")

# A genuine violation report is a few hundred bytes to ~2 KB.
CSP_REPORT_MAX_BYTES = 16 * 1024


@csrf_exempt
@require_POST
def csp_report_view(request):
    """
    Collects Content-Security-Policy-Report-Only violation reports.

    Browsers POST these without a CSRF token, so this endpoint has to be
    exempt from CSRF protection. It only ever logs the body it's given
    (see logs/csp_violations.log) — reviewing that log is how violations
    get turned into policy fixes before the policy is switched from
    Report-Only to enforced.
    """
    # Unauthenticated and CSRF-exempt, so anyone can post here: refuse
    # anything bigger than a real report rather than logging it.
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
        report = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        logger.warning("Received unparseable CSP report from %s", request.META.get("REMOTE_ADDR"))
        return HttpResponse(status=204)

    logger.info("CSP violation: %s", json.dumps(report))
    return HttpResponse(status=204)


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
