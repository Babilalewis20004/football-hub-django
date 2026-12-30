import json

from django.test import TestCase, Client
from django.urls import reverse

from config.views import CSP_REPORT_MAX_BYTES, CSP_REPORT_MAX_VIOLATIONS, CSP_REPORT_VALUE_LENGTH


class CspReportViewTests(TestCase):

    def setUp(self):
        self.client = Client()

    def report(self, body, content_type="application/csp-report", **extra):
        """(status, log lines) for one report body."""
        with self.assertLogs("csp", level="INFO") as logs:
            response = self.client.post(reverse("csp_report"), data=body, content_type=content_type, **extra)
        return response.status_code, [record.getMessage() for record in logs.records]

    def test_unexpected_json_is_ignored(self):
        """FR-03: whatever arrives, the answer is 204 and one short line."""
        half = CSP_REPORT_MAX_BYTES // 2
        for body in (
            "", "null", "true", "42", '"text"', "[]", "{}", "[1, null, [], {}]", '{"csp-report": null}',
            '{"csp-report": ["x"]}', '{"csp-report": {"blocked-uri": {"a": 1}}}', '[{"type": "csp-violation"}]',
            '[{"type": "deprecation", "body": {"id": "x"}}]', "NaN", "9" * 5000, "\ufeff{}", "\\ud800",
            "[" * CSP_REPORT_MAX_BYTES, "[" * half + "]" * half, '{"a":' * 2500 + "1" + "}" * 2500,
            '{"csp-report": {"document-uri": "https://[bad"}}', b"\xff\xfe\x00",
        ):
            with self.subTest(body=body[:40]):
                status, lines = self.report(body, REMOTE_ADDR="198.51.100.7")
                self.assertEqual(status, 204)
                self.assertEqual(lines, ["Ignored a CSP report that is not one, from 198.51.100.7"])

    def test_a_report_is_logged_without_private_parts(self):
        status, lines = self.report(json.dumps({"csp-report": {
            "document-uri": "https://user:pw@example.test/profile/?email=a@b.test#frag",
            "referrer": "https://example.test/chat/private-room/",
            "violated-directive": "script-src-elem",
            "effective-directive": "script-src-elem",
            "original-policy": "default-src 'self'; script-src 'nonce-abc'",
            "blocked-uri": "inline",
            "script-sample": "var card = '4111'",
            "source-file": "https://example.test/static/a.js?v=1",
            "line-number": 12,
            "disposition": "enforce",
            "made-up": "anything",
        }}))
        self.assertEqual(status, 204)
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0].partition(": ")[2]), {
            "directive": "script-src-elem", "blocked": "inline", "document": "https://example.test/profile/",
            "source": "https://example.test/static/a.js", "line": "12", "disposition": "enforce",
        })

    def test_the_reporting_api_format_is_read_too(self):
        violation = {"type": "csp-violation", "body": {
            "documentURL": "https://example.test/", "effectiveDirective": "img-src",
            "blockedURL": "https://tracker.test/p.gif?id=7", "disposition": "report"}}
        status, lines = self.report(json.dumps([violation] * (CSP_REPORT_MAX_VIOLATIONS + 3)),
                                    content_type="application/reports+json")
        self.assertEqual(status, 204)
        self.assertEqual(len(lines), CSP_REPORT_MAX_VIOLATIONS)
        self.assertIn('"blocked": "https://tracker.test/p.gif"', lines[0])

    def test_long_values_are_cut(self):
        _, lines = self.report(json.dumps({"csp-report": {"blocked-uri": "x" * 9000}}))
        self.assertLess(len(lines[0]), CSP_REPORT_VALUE_LENGTH + 60)

    def test_valid_csp_report_returns_204(self):
        payload = json.dumps({"csp-report": {"violated-directive": "script-src"}})
        response = self.client.post(
            reverse("csp_report"),
            data=payload,
            content_type="application/csp-report",
        )
        self.assertEqual(response.status_code, 204)

    def test_malformed_json_still_returns_204(self):
        response = self.client.post(
            reverse("csp_report"),
            data="not-json",
            content_type="application/csp-report",
        )
        self.assertEqual(response.status_code, 204)

    def test_get_not_allowed(self):
        response = self.client.get(reverse("csp_report"))
        self.assertEqual(response.status_code, 405)

    def test_oversized_report_is_refused_and_not_logged(self):
        payload = json.dumps({"csp-report": {"blocked-uri": "x" * CSP_REPORT_MAX_BYTES}})

        with self.assertNoLogs("csp", level="INFO"):
            response = self.client.post(
                reverse("csp_report"), data=payload, content_type="application/csp-report",
            )

        self.assertEqual(response.status_code, 413)

    def test_csrf_exempt(self):
        csrf_client = Client(enforce_csrf_checks=True)
        payload = json.dumps({"csp-report": {}})
        response = csrf_client.post(
            reverse("csp_report"),
            data=payload,
            content_type="application/csp-report",
        )
        self.assertEqual(response.status_code, 204)


class RobotsTxtViewTests(TestCase):

    def setUp(self):
        self.client = Client()

    def test_robots_txt_returns_200_plain_text(self):
        response = self.client.get(reverse("robots_txt"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/plain")

    def test_robots_txt_disallows_admin_and_references_sitemap(self):
        response = self.client.get(reverse("robots_txt"))
        content = response.content.decode()
        self.assertIn("Disallow: /admin/", content)
        self.assertIn("Sitemap: ", content)
        self.assertIn("/sitemap.xml", content)

    def test_post_not_allowed(self):
        response = self.client.post(reverse("robots_txt"))
        self.assertEqual(response.status_code, 405)
