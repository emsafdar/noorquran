"""Vercel build step: migrate the hosted database, then collect static files.

Vercel also runs collectstatic automatically, but doing it here makes local
`python build.py` behave the same way. Locally (no DATABASE_URL) migrations are
skipped so this never tries to write a SQLite file during a build.

Two builds can overlap on the same Postgres database. A transaction-scoped
advisory lock serialises `migrate` so parallel deployments cannot race.
"""
import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

from django.core.management import execute_from_command_line  # noqa: E402
from django.db import connection  # noqa: E402

MIGRATION_LOCK_ID = 847213905


def _migrate_with_lock():
    engine = connection.settings_dict["ENGINE"]
    if engine != "django.db.backends.postgresql":
        # SQLite/local dev is handled by `manage.py migrate`, not by builds.
        return
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_lock(%s)", [MIGRATION_LOCK_ID])
        try:
            execute_from_command_line(["manage.py", "migrate", "--noinput"])
        finally:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [MIGRATION_LOCK_ID])


def main():
    if os.environ.get("DATABASE_URL"):
        _migrate_with_lock()
    execute_from_command_line(["manage.py", "collectstatic", "--noinput"])


if __name__ == "__main__":
    main()
