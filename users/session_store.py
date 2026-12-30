"""
Database session store: activity that only moves forward (TM-02), and
sign-outs that nothing undoes (Stage 12-E, E1).

Three differences from Django's database backend:

1. Saving an existing session re-reads its row under a row lock and keeps
   the later of the two `last_activity` values. An HTTP request reads its
   session when it starts and writes all of it when it ends; without this it
   would overwrite activity a socket recorded in between
   (users.session_policy.touch_activity).

2. cycle_key() on a signed-in session first locks the old row and refuses
   with SessionInterrupted (HTTP 400) if that session is gone. Django's
   version copies the data it read earlier into a new row and never looks:
   a sign-out, an eviction or an administrator's reset that finished in
   between would be undone, with a working session under the new key.

3. The other order: a sign-out that still carries the old key after the key
   was rotated. Rotation leaves a mark (its own row, holding only the new
   key, under a name no cookie can have) and delete() follows it, so ending
   the old session ends its successor too. Marks count for ROTATION_MEMORY;
   `clearsessions` (manage.py run_maintenance) removes them afterwards.

As in Django, an existing session is only ever UPDATEd: one that was deleted
meanwhile is never recreated. The save raises UpdateError and the request
gets SessionInterrupted. The async methods run the same code.

Enable with SESSION_ENGINE = "users.session_store".
"""
import hashlib
import re
from datetime import timedelta

from asgiref.sync import sync_to_async
from django.contrib.auth import SESSION_KEY
from django.contrib.sessions.backends import db
from django.contrib.sessions.exceptions import SessionInterrupted
from django.db import router, transaction
from django.utils import timezone

LAST_ACTIVITY_SESSION_KEY = "last_activity"

ROTATED_TO_KEY = "_fh_rotated_to"
# How long a sign-out carrying a rotated key still reaches the new session.
# Longer than any request takes; a key kept for longer ends nothing.
ROTATION_MEMORY = timedelta(minutes=5)
MAX_ROTATIONS_FOLLOWED = 10

# Django's keys are 32 characters of a-z0-9; the column holds 40.
_KEY = re.compile(r"[A-Za-z0-9]{8,40}")


def _mark_name(session_key):
    """Row name of the mark a rotated key leaves. The "-" keeps it out of
    _KEY, so it can never be loaded as somebody's session."""
    return "rot-" + hashlib.sha256(session_key.encode()).hexdigest()[:36]


class SessionStore(db.SessionStore):
    def _validate_session_key(self, key):
        """Anything else in the cookie names no session, and is not sent to
        the database (which answers a NUL with an error)."""
        return bool(key) and _KEY.fullmatch(key) is not None

    def _rows(self):
        return self.model.objects.using(router.db_for_write(self.model, instance=None))

    def _atomic(self):
        return transaction.atomic(using=router.db_for_write(self.model, instance=None))

    def _lock(self, session_key):
        return self._rows().select_for_update().filter(session_key=session_key).first()

    def _keep_newest_activity(self, row):
        mine = self._session.get(LAST_ACTIVITY_SESSION_KEY)
        stored = self.decode(row.session_data).get(LAST_ACTIVITY_SESSION_KEY)
        if mine is not None and stored is not None and stored > mine:
            self._session[LAST_ACTIVITY_SESSION_KEY] = stored

    def save(self, must_create=False):
        if must_create or self.session_key is None or not self.accessed:
            return super().save(must_create=must_create)

        with self._atomic():
            row = self._lock(self.session_key)
            if row is not None:
                self._keep_newest_activity(row)
            return super().save(must_create=False)

    async def asave(self, must_create=False):
        """Django's async save writes the row directly (db.SessionStore.asave
        does not call save()), which would skip the activity merge above.
        Nothing in the deployed entry points calls it today (R-W1B-14), so
        this only closes the path for any future async caller: every async
        save, including acreate(), goes through save()."""
        return await sync_to_async(self.save, thread_sensitive=True)(must_create=must_create)

    def cycle_key(self):
        data = self._session
        old_key = self.session_key
        if not old_key or SESSION_KEY not in data:
            return super().cycle_key()  # anonymous: there is no sign-out to respect

        try:
            with self._atomic():
                row = self._lock(old_key)
                if row is None or row.expire_date <= timezone.now():
                    raise SessionInterrupted(
                        "The session ended or was renewed by another request while this one ran."
                    )
                self._keep_newest_activity(row)
                self.create()
                self._rows().create(
                    session_key=_mark_name(old_key),
                    session_data=self.encode({ROTATED_TO_KEY: self.session_key}),
                    expire_date=timezone.now() + ROTATION_MEMORY,
                )
                row.delete()  # its sockets close after the commit (users.signals)
        except BaseException:
            self._session_key = old_key
            raise
        self._session_cache = data

    async def acycle_key(self):
        await sync_to_async(self.cycle_key, thread_sensitive=True)()

    def _successor(self, session_key):
        mark = self._rows().filter(
            session_key=_mark_name(session_key), expire_date__gt=timezone.now(),
        ).first()
        return self.decode(mark.session_data).get(ROTATED_TO_KEY) if mark is not None else None

    def delete(self, session_key=None):
        """End a session or, if its key was rotated moments ago, the session
        that replaced it. The row lock waits for a rotation in progress."""
        if session_key is None:
            session_key = self.session_key
        with self._atomic():
            for _ in range(MAX_ROTATIONS_FOLLOWED):
                if session_key is None:
                    return
                row = self._lock(session_key)
                if row is not None:
                    row.delete()
                    return
                session_key = self._successor(session_key)

    async def adelete(self, session_key=None):
        await sync_to_async(self.delete, thread_sensitive=True)(session_key)


def end_session(session_key):
    """Sign out whatever `session_key` stands for: a live session, or the one
    that replaced it moments ago. Anything else is ignored."""
    SessionStore(session_key).delete()
