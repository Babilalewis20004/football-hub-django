"""Consolidated brief C/J/L: deployment configuration invariants.

Static checks on the files that ship (nginx, compose, entrypoint, CI) plus
the Django-side checks and headers. Runtime behaviour (nginx -t, TLS
handshakes, limits under load) is verified separately against a throwaway
stack in Phase 3 and is not claimed here.
"""
import importlib.util
import re
from pathlib import Path

from django.conf import settings
from django.core.checks import run_checks
from django.test import SimpleTestCase, TestCase, override_settings

ROOT = Path(settings.BASE_DIR)
NGINX = ROOT / 'docker' / 'nginx'


def _read(*parts):
    path = ROOT.joinpath(*parts)
    if not path.exists():
        raise FileNotFoundError(path)
    return path.read_text(encoding='utf-8')


class NginxConfigTests(SimpleTestCase):
    def setUp(self):
        if not (NGINX / 'default.conf').exists():
            self.skipTest('docker/nginx not in this build context')
        self.conf = _read('docker', 'nginx', 'default.conf')

    def test_tls_conf_is_generated_from_default_conf(self):
        spec = importlib.util.spec_from_file_location('build_tls_conf', NGINX / 'build_tls_conf.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertEqual(
            _read('docker', 'nginx', 'tls.conf'), module.build(self.conf),
            'tls.conf is stale: run python docker/nginx/build_tls_conf.py',
        )

    def test_tls_conf_redirects_plain_http_and_uses_modern_protocols(self):
        tls = _read('docker', 'nginx', 'tls.conf')
        self.assertIn('return 301 https://$host$request_uri;', tls)
        self.assertIn('listen 443 ssl;', tls)
        self.assertIn('ssl_protocols TLSv1.2 TLSv1.3;', tls)
        self.assertNotRegex(tls, r'ssl_protocols[^;]*TLSv1(\.0|\.1)?[ ;]')

    def test_request_limits_and_rate_zones(self):
        for directive in ('client_max_body_size', 'limit_req_zone', 'limit_conn_zone', 'server_tokens off'):
            self.assertIn(directive, self.conf)
        self.assertIn('limit_req_status 429', self.conf)

    def _location(self, start):
        block = self.conf[self.conf.index(start):]
        return block[:block.index('\n    }')]

    def test_uploads_are_sent_only_when_django_says_so(self):
        # Stage 12-E: nginx used to give any file under /media/ to anybody.
        public = self._location('location /media/ {')
        self.assertIn('proxy_pass http://django_app;', public)
        self.assertNotIn('root', public)
        for start in (r'location ~* ^/protected-media/(?<fh_image>.+\.(?:jpe?g|png|webp|gif))$ {',
                      'location /protected-media/ {'):
            with self.subTest(location=start):
                self.assertRegex(self._location(start), r'\{\n\s*internal;')
        files = self._location('location ~* ^/protected-media/')
        self.assertIn('nosniff', files)
        self.assertIn('sandbox', files)
        # Everything else in the volume (an uploaded .html, .svg...) is refused.
        self.assertIn('return 404;', self._location('location /protected-media/ {'))
        self.assertEqual(re.findall(r'\b(?:root|alias)\s+(\S+);', self.conf), ['/app/media/$fh_image'])

    def test_django_and_nginx_agree_on_the_protected_location(self):
        compose = _read('docker-compose.prod.yml')
        self.assertIn('MEDIA_ACCEL_REDIRECT: /protected-media/', compose)
        size = re.search(r'client_max_body_size (\d+)M;', self.conf).group(1)
        self.assertEqual(settings.MAX_REQUEST_BYTES, int(size) * 1024 * 1024)

    def test_token_links_are_matched_before_the_credential_location(self):
        # nginx uses the first matching regex location: the token-link one
        # (log masking, no Referer) must precede the broader credential
        # one, whose /password-reset/ prefix would otherwise swallow it.
        token = self.conf.find('location ~ ^/(?:password-reset/confirm/')
        credential = self.conf.find('location ~ ^/(?:login/|password-reset/')
        self.assertNotEqual(token, -1)
        self.assertNotEqual(credential, -1)
        self.assertLess(token, credential)


class ComposeAndEntrypointTests(SimpleTestCase):
    def test_runtime_image_ships_no_pip(self):
        # Consolidated Phase 3 F-07/F-16: no package installer in the shipped
        # image (the system pip and the venv's pip are both removed).
        final_stage = _read('Dockerfile').rsplit('\nFROM ', 1)[1]
        self.assertIn('RUN python -m pip uninstall --yes --quiet pip', final_stage)
        self.assertIn('RUN /opt/venv/bin/python -m pip uninstall --yes --quiet pip', final_stage)
        self.assertNotRegex(final_stage, r'pip install(?! -r)')

    def test_nginx_image_is_maintained_and_pinned(self):
        prod = _read('docker-compose.prod.yml')
        self.assertNotIn('nginx:1.27', prod)
        self.assertRegex(prod, r'image: nginx:1\.30-alpine@sha256:[0-9a-f]{64}')

    def test_every_image_is_pinned_by_digest(self):
        # The hardened overlays add no image of their own.
        for name in ('docker-compose.override.yml', 'docker-compose.secrets.yml', 'docker-compose.tls.yml'):
            self.assertNotIn('image:', _read(name))
        for name in ('docker-compose.yml', 'docker-compose.prod.yml'):
            for image in re.findall(r'^\s*image:\s*(\S+)', _read(name), re.M):
                with self.subTest(file=name, image=image):
                    self.assertRegex(image, r'@sha256:[0-9a-f]{64}$')
        for base in re.findall(r'^FROM\s+(\S+)', _read('Dockerfile'), re.M):
            with self.subTest(base=base):
                self.assertRegex(base, r'@sha256:[0-9a-f]{64}$')

    def test_worker_uses_json_and_the_allowlisted_job_class(self):
        compose = _read('docker-compose.yml')
        self.assertIn('--job-class core.jobs.AllowlistedJob', compose)
        self.assertIn('--serializer rq.serializers.JSONSerializer', compose)

    def test_daphne_frame_and_message_caps(self):
        entry = _read('docker', 'entrypoint.sh')
        self.assertIn('--websocket-max-message-size', entry)
        self.assertIn('--websocket-max-frame-size', entry)

    def test_redis_rq_user_pubsub_is_narrowed(self):
        start = _read('docker', 'redis', 'start.sh')
        rq_user = next(line for line in start.splitlines() if line.startswith('user fh_rq '))
        self.assertIn('resetchannels &rq:pubsub:*', rq_user)
        self.assertNotIn('allchannels', rq_user)
        self.assertNotIn('&rq:*', rq_user)

    def test_tls_material_is_never_in_the_repository_or_image(self):
        self.assertIn('.tls/', _read('.gitignore'))
        self.assertIn('.tls/', _read('.dockerignore'))


class CiSupplyChainTests(SimpleTestCase):
    def test_every_action_is_pinned_to_a_commit(self):
        workflows = ROOT / '.github' / 'workflows'
        if not workflows.exists():
            self.skipTest('.github not in this build context')
        for path in workflows.glob('*.yml'):
            for line in path.read_text(encoding='utf-8').splitlines():
                match = re.match(r'\s*(?:-\s*)?uses:\s*(\S+)', line)
                if match and not match.group(1).startswith(('./', 'docker://')):
                    with self.subTest(workflow=path.name, uses=match.group(1)):
                        self.assertRegex(match.group(1), r'@[0-9a-f]{40}$')

    def test_checkout_does_not_persist_the_token(self):
        workflows = ROOT / '.github' / 'workflows'
        if not workflows.exists():
            self.skipTest('.github not in this build context')
        for path in workflows.glob('*.yml'):
            text = path.read_text(encoding='utf-8')
            self.assertEqual(text.count('actions/checkout@'), text.count('persist-credentials: false'), path.name)


class DeployCheckTests(SimpleTestCase):
    def ids(self, **overrides):
        with override_settings(**overrides):
            return {m.id for m in run_checks(include_deployment_checks=True)}

    def test_wildcard_host_is_an_error(self):
        self.assertIn('core.E001', self.ids(DEBUG=False, ALLOWED_HOSTS=['*']))

    def test_csrf_origin_rules(self):
        self.assertIn('core.E002', self.ids(CSRF_TRUSTED_ORIGINS=['https://*.example.com']))
        self.assertIn('core.E003', self.ids(SECURE_SSL_REDIRECT=True, CSRF_TRUSTED_ORIGINS=['http://example.com']))
        self.assertNotIn('core.E003', self.ids(SECURE_SSL_REDIRECT=True, CSRF_TRUSTED_ORIGINS=['https://example.com']))

    def test_forwarded_host_is_refused(self):
        self.assertIn('core.E004', self.ids(USE_X_FORWARDED_HOST=True))

    def test_tls_redirect_without_proxy_header_warns(self):
        self.assertIn('core.W001', self.ids(SECURE_SSL_REDIRECT=True, SECURE_PROXY_SSL_HEADER=None))

    def test_pickle_queue_is_an_error(self):
        queues = {'fh_jobs': {'URL': 'redis://x/0', 'SERIALIZER': 'rq.serializers.DefaultSerializer'}}
        self.assertIn('core.E011', self.ids(RQ_QUEUES=queues, RQ_JOB_QUEUE='fh_jobs'))
        self.assertIn('core.E010', self.ids(RQ_QUEUES={}, RQ_JOB_QUEUE='fh_jobs'))

    def test_shipped_settings_pass_the_job_checks(self):
        self.assertFalse({'core.E010', 'core.E011'} & self.ids())


class SecurityHeaderTests(TestCase):
    def test_permissions_policy_and_baseline_headers(self):
        response = self.client.get('/')
        self.assertEqual(response['Permissions-Policy'], settings.PERMISSIONS_POLICY)
        self.assertIn('camera=()', response['Permissions-Policy'])
        self.assertEqual(response['X-Content-Type-Options'], 'nosniff')
        self.assertIn('X-Request-ID', response)

    def test_unknown_host_is_rejected(self):
        self.assertEqual(self.client.get('/', HTTP_HOST='evil.example').status_code, 400)
