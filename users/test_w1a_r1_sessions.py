"""
W1-A-R1 (TM-02): concurrent HTTP and WebSocket writes to one session.

HTTP requests save the whole session (users.session_store); sockets record
activity in place (users.session_policy.touch_activity). Neither may lose the
other's data, move the activity stamp backwards, or recreate a session that
was deleted meanwhile.
"""
import threading
import time
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.sessions.backends.base import UpdateError
from django.contrib.sessions.models import Session
from django.db import connections
from django.test import Client, TransactionTestCase

from .session_policy import LAST_ACTIVITY_SESSION_KEY, touch_activity
from .session_store import SessionStore

User = get_user_model()


def stored(key, name=LAST_ACTIVITY_SESSION_KEY):
    return SessionStore(key).get(name)


class SessionWriteTestCase(TransactionTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="w1a-r1", password="Synthetic-R1-pass!")
        client = Client()
        client.force_login(self.user)
        self.key = client.session.session_key
        self.t0 = time.time() - 120
        store = SessionStore(self.key)
        store[LAST_ACTIVITY_SESSION_KEY] = self.t0
        store.save()


class InterleavedWriteTests(SessionWriteTestCase):
    def test_http_save_after_socket_activity_keeps_both(self):
        """HTTP request reads the session, a socket records newer activity,
        then the request saves: its own change survives and the activity
        stamp does not go back."""
        http = SessionStore(self.key)
        http[LAST_ACTIVITY_SESSION_KEY] = self.t0 + 1  # the request's own stamp
        self.assertTrue(touch_activity(self.key, self.user, now=self.t0 + 100))
        http["w1a_http_marker"] = "kept"
        http.save()
        self.assertEqual(stored(self.key), self.t0 + 100)
        self.assertEqual(stored(self.key, "w1a_http_marker"), "kept")

    def test_stock_backend_would_move_the_stamp_backwards(self):
        """Why users.session_store exists: Django's own database backend
        saves the request's older stamp over the socket's newer one."""
        from django.contrib.sessions.backends.db import SessionStore as StockStore

        http = StockStore(self.key)
        http[LAST_ACTIVITY_SESSION_KEY] = self.t0 + 1
        self.assertTrue(touch_activity(self.key, self.user, now=self.t0 + 100))
        http.save()
        self.assertEqual(stored(self.key), self.t0 + 1)

    def test_socket_activity_after_http_save_keeps_both(self):
        http = SessionStore(self.key)
        http["w1a_http_marker"] = "kept"
        http[LAST_ACTIVITY_SESSION_KEY] = self.t0 + 50
        http.save()
        self.assertTrue(touch_activity(self.key, self.user, now=self.t0 + 200))
        self.assertEqual(stored(self.key), self.t0 + 200)
        self.assertEqual(stored(self.key, "w1a_http_marker"), "kept")

    def test_activity_never_moves_backwards(self):
        self.assertTrue(touch_activity(self.key, self.user, now=self.t0 + 200))
        self.assertTrue(touch_activity(self.key, self.user, now=self.t0 + 10))  # late/skewed writer
        self.assertEqual(stored(self.key), self.t0 + 200)
        http = SessionStore(self.key)
        http[LAST_ACTIVITY_SESSION_KEY] = self.t0 + 20
        http.save()
        self.assertEqual(stored(self.key), self.t0 + 200)

    def test_http_save_of_a_deleted_session_does_not_recreate_it(self):
        http = SessionStore(self.key)
        http["w1a_http_marker"] = "x"
        Session.objects.filter(pk=self.key).delete()  # logout elsewhere
        with self.assertRaises(UpdateError):
            http.save()
        self.assertFalse(Session.objects.filter(pk=self.key).exists())

    def test_socket_activity_on_a_deleted_session_does_not_recreate_it(self):
        Session.objects.filter(pk=self.key).delete()
        self.assertFalse(touch_activity(self.key, self.user, now=self.t0 + 100))
        self.assertFalse(Session.objects.filter(pk=self.key).exists())

    def test_socket_activity_for_another_user_is_refused(self):
        other = User.objects.create_user(username="w1a-r1-other", password="Synthetic-R1-pass!")
        self.assertFalse(touch_activity(self.key, other, now=self.t0 + 100))
        self.assertEqual(stored(self.key), self.t0)


@mock.patch("users.session_policy.SOCKET_ACTIVITY_REFRESH_SECONDS", 0)
class ParallelWriteTests(SessionWriteTestCase):
    """Real threads, each with its own database connection, on the real
    clock (every socket write lands: the 60 s refresh step is set to 0)."""

    def run_threads(self, *targets):
        errors = []

        def wrap(target):
            def run():
                try:
                    target()
                except Exception as exc:  # collected and asserted below
                    errors.append(exc)
                finally:
                    connections.close_all()
            return run

        threads = [threading.Thread(target=wrap(t)) for t in targets]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        return errors

    def test_parallel_http_and_socket_writes_keep_the_stamp_monotonic(self):
        observed = []
        done = threading.Event()
        socket_started = []

        def socket_writer():
            socket_started.append(time.time())
            for _ in range(40):
                self.assertTrue(touch_activity(self.key, self.user))
                time.sleep(0.005)

        def http_writer():
            for i in range(40):
                http = SessionStore(self.key)
                http[LAST_ACTIVITY_SESSION_KEY] = time.time() - 5  # the request started earlier
                http[f"w1a_req_{i}"] = i
                http.save()

        def watcher():
            while not done.is_set():
                value = stored(self.key)
                if value is not None:
                    observed.append(value)
            connections.close_all()

        watch = threading.Thread(target=watcher)
        watch.start()
        errors = self.run_threads(socket_writer, http_writer, http_writer)
        done.set()
        watch.join(10)

        self.assertEqual(errors, [])
        self.assertGreater(len(observed), 10)
        self.assertEqual(observed, sorted(observed), "activity stamp moved backwards")
        self.assertGreaterEqual(stored(self.key), socket_started[0])
        self.assertEqual(stored(self.key), max(observed + [stored(self.key)]))

    def test_logout_during_socket_activity(self):
        results = []
        started = threading.Event()

        def socket_writer():
            for _ in range(200):
                results.append(touch_activity(self.key, self.user))
                started.set()
                time.sleep(0.002)

        def logout():
            started.wait(5)
            time.sleep(0.05)
            SessionStore(self.key).flush()

        errors = self.run_threads(socket_writer, logout)
        self.assertEqual(errors, [])
        self.assertFalse(Session.objects.filter(pk=self.key).exists())
        self.assertIn(True, results)
        self.assertIn(False, results)
        # Once refused, never accepted again: the session stayed deleted.
        first_refusal = results.index(False)
        self.assertNotIn(True, results[first_refusal:])
