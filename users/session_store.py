"""
Database session store whose activity stamp never moves backwards (TM-02).

Django's database backend writes the whole session on every save. An HTTP
request reads its session when it starts and saves it when it ends, so a
socket that recorded activity in between (users.session_policy.
touch_activity) would have that newer stamp overwritten with the request's
older one. This store re-reads the stored row under a row lock before saving
an existing session and keeps the later of the two `last_activity` values.

Everything else is Django's behaviour: an existing session is saved with an
UPDATE only, so a session deleted meanwhile (logout elsewhere, eviction) is
never recreated - the save raises UpdateError and the request gets
SessionInterrupted, as with the stock backend.

Enable with SESSION_ENGINE = "users.session_store".
"""
from django.contrib.sessions.backends import db
from django.db import router, transaction

LAST_ACTIVITY_SESSION_KEY = "last_activity"


class SessionStore(db.SessionStore):
    def save(self, must_create=False):
        if must_create or self.session_key is None or not self.accessed:
            return super().save(must_create=must_create)

        using = router.db_for_write(self.model, instance=None)
        with transaction.atomic(using=using):
            row = (
                self.model.objects.using(using)
                .select_for_update()
                .filter(session_key=self.session_key)
                .first()
            )
            if row is not None:
                mine = self._session.get(LAST_ACTIVITY_SESSION_KEY)
                stored = self.decode(row.session_data).get(LAST_ACTIVITY_SESSION_KEY)
                if mine is not None and stored is not None and stored > mine:
                    self._session[LAST_ACTIVITY_SESSION_KEY] = stored
            return super().save(must_create=False)

    async def asave(self, must_create=False):
        """Django's async save writes the row directly (db.SessionStore.asave
        does not call save()), which would skip the activity merge above.
        Nothing in the deployed entry points calls it today (R-W1B-14), so
        this only closes the path for any future async caller: every async
        save, including acreate()/acycle_key(), goes through save()."""
        from asgiref.sync import sync_to_async

        return await sync_to_async(self.save, thread_sensitive=True)(must_create=must_create)
