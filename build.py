"""Vercel build step: migrate the hosted database, then collect static files.

Vercel also runs collectstatic automatically, but doing it here makes local
`python build.py` behave the same way. Locally (no DATABASE_URL) migrations are
skipped so this never tries to write a SQLite file during a build.
"""
import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

from django.core.management import execute_from_command_line  # noqa: E402


def main():
    if os.environ.get("DATABASE_URL"):
        execute_from_command_line(["manage.py", "migrate", "--noinput"])
    execute_from_command_line(["manage.py", "collectstatic", "--noinput"])


if __name__ == "__main__":
    main()
