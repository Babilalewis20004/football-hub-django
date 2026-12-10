"""Load-test the assistant's streaming endpoint on a running server.

Creates throwaway reader accounts with sessions directly in the database
(so run it where the target's database is reachable), has each run a few
turns concurrently, and meanwhile probes a cheap page every 100 ms: if the
async server's event loop were blocked by streaming, the probe's latency
would jump. The accounts (and their conversations) are deleted afterwards.

Point it at a deployment started with the offline model so it measures the
server, not a provider, and costs nothing:

    ASSISTANT_ENABLED=True ASSISTANT_STAFF_ONLY=False \\
    ASSISTANT_MODEL=loadtest:stream ASSISTANT_ALLOW_LOADTEST_MODEL=True  (server)
    manage.py assistant_loadtest --base-url http://127.0.0.1:8000 --users 50
"""
import asyncio
import secrets
import ssl
import statistics
import time
from dataclasses import dataclass, field

import httpx
from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY, get_user_model
from django.contrib.sessions.backends.db import SessionStore
from django.core.management.base import BaseCommand, CommandError
from django.urls import reverse

USERNAME_PREFIX = 'assistant-loadtest-'


@dataclass
class StreamResult:
    ok: bool
    reason: str = ''
    ttft_ms: float | None = None
    total_ms: float = 0.0


@dataclass
class Totals:
    streams: list = field(default_factory=list)
    creates: list = field(default_factory=list)     # ms to create each conversation
    probes: list = field(default_factory=list)      # (seconds into the run, ms)
    probe_errors: int = 0
    started: float = 0.0


def pct(values, p):
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, max(0, round(p / 100 * (len(ordered) - 1))))], 1)


class Command(BaseCommand):
    help = 'Run concurrent assistant streams against a server and report latency and event-loop health.'

    def add_arguments(self, parser):
        parser.add_argument('--base-url', default='http://127.0.0.1:8000')
        parser.add_argument('--users', type=int, default=20, help='Concurrent readers (default 20).')
        parser.add_argument('--turns', type=int, default=3, help='Questions per reader, one after another (default 3).')
        parser.add_argument('--question', default='Who won the derby?')
        parser.add_argument('--probe-path', default='/login/', help='Cheap page polled during the test.')
        parser.add_argument('--timeout', type=float, default=120.0, help='Per-stream timeout in seconds.')

    def handle(self, *args, **options):
        if not 1 <= options['users'] <= 1000 or not 1 <= options['turns'] <= 50:
            raise CommandError('--users must be 1-1000 and --turns 1-50.')
        users, session_keys = self._create_users(options['users'])
        self.stdout.write(f"Created {len(users)} load-test readers; running {options['turns']} turn(s) each...")
        try:
            started = time.monotonic()
            totals = asyncio.run(self._run(session_keys, options))
            elapsed = time.monotonic() - started
        finally:
            self._delete_users(users, session_keys)
        self._report(totals, elapsed)

    # ---- accounts ----------------------------------------------------------

    def _create_users(self, count):
        User = get_user_model()
        backend = (settings.AUTHENTICATION_BACKENDS or ['django.contrib.auth.backends.ModelBackend'])[0]
        run_id = secrets.token_hex(3)
        users, keys = [], []
        for n in range(count):
            user = User.objects.create_user(
                username=f'{USERNAME_PREFIX}{run_id}-{n}', email=f'loadtest-{run_id}-{n}@example.invalid',
            )  # no usable password: only the session below can sign in
            session = SessionStore()
            session[SESSION_KEY] = str(user.pk)
            session[BACKEND_SESSION_KEY] = backend
            session[HASH_SESSION_KEY] = user.get_session_auth_hash()
            session.create()
            users.append(user)
            keys.append(session.session_key)
        return users, keys

    def _delete_users(self, users, session_keys):
        for key in session_keys:
            SessionStore(session_key=key).delete()
        deleted = get_user_model().objects.filter(pk__in=[u.pk for u in users]).delete()[0]
        self.stdout.write(f'Cleaned up ({deleted} rows).')

    # ---- traffic -----------------------------------------------------------

    async def _run(self, session_keys, options):
        totals = Totals(started=time.monotonic())
        done = asyncio.Event()
        base = options['base_url'].rstrip('/')
        # Loading the CA bundle takes ~1 s and blocks this process's event loop;
        # doing it once per client would show up as fake server latency.
        options = {**options, 'ssl_context': ssl.create_default_context()}
        async with httpx.AsyncClient(base_url=base, timeout=options['timeout'],
                                     verify=options['ssl_context']) as probe_client:
            probe = asyncio.create_task(self._probe(probe_client, options['probe_path'], totals, done))
            await asyncio.gather(*(self._reader(base, key, options, totals) for key in session_keys))
            done.set()
            await probe
        return totals

    async def _probe(self, client, path, totals, done):
        while not done.is_set():
            started = time.monotonic()
            try:
                response = await client.get(path)
                if response.status_code >= 500:
                    totals.probe_errors += 1
                totals.probes.append((started - totals.started, (time.monotonic() - started) * 1000))
            except httpx.HTTPError:
                totals.probe_errors += 1
            await asyncio.sleep(0.1)

    async def _reader(self, base, session_key, options, totals):
        csrf = secrets.token_hex(16)  # any 32-char token works when cookie and header match
        cookies = {settings.SESSION_COOKIE_NAME: session_key, settings.CSRF_COOKIE_NAME: csrf}
        headers = {'X-CSRFToken': csrf, 'Referer': base + '/'}
        async with httpx.AsyncClient(base_url=base, cookies=cookies, headers=headers,
                                     timeout=options['timeout'], verify=options['ssl_context']) as client:
            started = time.monotonic()
            response = await client.post(reverse('assistant:conversations'))
            totals.creates.append((time.monotonic() - started) * 1000)
            if response.status_code != 201:
                totals.streams.append(StreamResult(False, f'create conversation: HTTP {response.status_code}'))
                return
            url = reverse('assistant:messages', args=[response.json()['id']])
            for _ in range(options['turns']):
                totals.streams.append(await self._turn(client, url, options['question']))

    async def _turn(self, client, url, question):
        started = time.monotonic()
        result = StreamResult(False)
        try:
            async with client.stream('POST', url, json={'message': question}) as response:
                if response.status_code != 200:
                    result.reason = f'HTTP {response.status_code}'
                    await response.aread()
                    return result
                buffer = ''
                async for text in response.aiter_text():
                    buffer += text
                    if result.ttft_ms is None and 'event: delta' in buffer:
                        result.ttft_ms = (time.monotonic() - started) * 1000
                if 'event: done' in buffer:
                    result.ok = True
                else:
                    result.reason = 'error event' if 'event: error' in buffer else 'stream ended early'
        except httpx.HTTPError as exc:
            result.reason = type(exc).__name__
        finally:
            result.total_ms = (time.monotonic() - started) * 1000
        return result

    # ---- report --------------------------------------------------------------

    def _report(self, totals, elapsed):
        streams = totals.streams
        ok = [s for s in streams if s.ok]
        failures = {}
        for s in streams:
            if not s.ok:
                failures[s.reason] = failures.get(s.reason, 0) + 1
        ttft = [s.ttft_ms for s in ok if s.ttft_ms is not None]
        total = [s.total_ms for s in ok]

        self.stdout.write('')
        self.stdout.write(f'Streams: {len(streams)}  ok: {len(ok)}  failed: {len(streams) - len(ok)}'
                          + (f'  {failures}' if failures else ''))
        self.stdout.write(f'Elapsed: {elapsed:.1f} s   throughput: {len(ok) / elapsed:.1f} streams/s')
        self.stdout.write(f'Time to first token (ms): p50 {pct(ttft, 50)}  p95 {pct(ttft, 95)}  '
                          f'max {round(max(ttft), 1) if ttft else None}')
        self.stdout.write(f'Full stream (ms):         p50 {pct(total, 50)}  p95 {pct(total, 95)}  '
                          f'max {round(max(total), 1) if total else None}')
        creates = totals.creates
        self.stdout.write(f'Create conversation (ms): p50 {pct(creates, 50)}  p95 {pct(creates, 95)}  '
                          f'max {round(max(creates), 1) if creates else None}')
        probes = [ms for _, ms in totals.probes]
        slowest = max(totals.probes, key=lambda p: p[1]) if totals.probes else None
        self.stdout.write(
            f'Probe page while streaming (ms): n={len(probes)}  p50 {pct(probes, 50)}  p95 {pct(probes, 95)}  '
            f'max {round(slowest[1], 1) if slowest else None}'
            + (f' (at {slowest[0]:.1f} s)' if slowest else '')
            + f'  errors {totals.probe_errors}'
            + (f'  mean {round(statistics.mean(probes), 1)}' if probes else '')
        )
        if len(ok) < len(streams):
            raise CommandError('Some streams failed (see above).')
