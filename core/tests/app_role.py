"""Act as the deployed application role inside a test.

The test database user owns the tables, as the migrator does in Docker, so a
guard that only restricts *other* roles needs a second role to be tested
against. This one is NOLOGIN, has the privileges the application role gets
from docker/postgres/initdb, and disappears with the test's transaction.
Use it in a TestCase:

    class SomeTests(AppRoleMixin, TestCase):
        def test_x(self):
            with self.acting_as_app():
                ...                      # ORM calls and commands included
"""
from contextlib import contextmanager

from django.db import DatabaseError, connection, transaction

APP_ROLE = 'fh_test_app_role'


class AppRoleMixin:
    def setUp(self):
        super().setUp()
        if connection.vendor != 'postgresql':
            self.skipTest('PostgreSQL roles')
        with connection.cursor() as cursor:
            cursor.execute('SELECT rolsuper OR rolcreaterole FROM pg_roles WHERE rolname = current_user')
            if not cursor.fetchone()[0]:
                self.skipTest('test database user cannot create a role to act as the app role')
            cursor.execute(f'CREATE ROLE {APP_ROLE} NOLOGIN')
            cursor.execute(f'GRANT {APP_ROLE} TO CURRENT_USER')
            cursor.execute(f'GRANT USAGE ON SCHEMA public TO {APP_ROLE}')
            cursor.execute(f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {APP_ROLE}')
            cursor.execute(f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {APP_ROLE}')

    @contextmanager
    def acting_as_app(self):
        """Leaving by an exception rolls back to the start, role included."""
        with transaction.atomic():
            with connection.cursor() as cursor:
                # Pending foreign-key checks run as whoever is current: do them first.
                cursor.execute('SET CONSTRAINTS ALL IMMEDIATE')
                cursor.execute('SET CONSTRAINTS ALL DEFERRED')
                cursor.execute(f'SET LOCAL ROLE {APP_ROLE}')
            yield
            with connection.cursor() as cursor:
                cursor.execute('RESET ROLE')

    def refused_as_app(self, action):
        """The database error `action()` gets as the application role."""
        with self.assertRaises(DatabaseError) as caught, self.acting_as_app():
            action()
        return str(caught.exception)
