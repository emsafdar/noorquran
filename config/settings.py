"""Django settings for the NoorQuran Academy backend.

Local:  no env vars needed — SQLite file next to manage.py + in-memory channels.
Vercel: set DATABASE_URL (Postgres) and REDIS_URL (shared channel layer).
No Docker is required in either case.
"""
import os
from pathlib import Path

import dj_database_url

BASE_DIR = Path(__file__).resolve().parent.parent

ON_VERCEL = os.environ.get("VERCEL") == "1"

SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "dev-only-insecure-secret-key")
DEBUG = os.environ.get("DJANGO_DEBUG", "0" if ON_VERCEL else "1") == "1"

# Deployed Vercel backend. Django expects a bare hostname here — no scheme or
# trailing slash. Derived origin is used for CSRF below.
BACKEND_HOST = "noorquran-flame.vercel.app"
BACKEND_ORIGIN = "https://" + BACKEND_HOST

# Vercel preview deployments get a new hostname per build (the hash changes).
# The wildcard covers all of them; the exact host below is the current preview.
VERCEL_HOST_SUFFIX = ".vercel.app"
PREVIEW_HOST = "noorquran-l9t5x1uz2-muhammad-safdars-projects.vercel.app"
PREVIEW_ORIGIN = "https://" + PREVIEW_HOST

_default_hosts = ".vercel.app" if ON_VERCEL else "*"
ALLOWED_HOSTS = [h.strip() for h in os.environ.get("DJANGO_ALLOWED_HOSTS", _default_hosts).split(",")]
for _host in (VERCEL_HOST_SUFFIX, BACKEND_HOST, PREVIEW_HOST):
    if _host not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(_host)

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "rest_framework.authtoken",
    "corsheaders",
    "channels",
    "academy",
]

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"  # Vercel prefers ASGI (needed for WebSockets)

# --- Database -------------------------------------------------------------
# Locally: a writable SQLite file inside the project.
# On Vercel / any host: DATABASE_URL from Vercel Postgres, Neon, Supabase, etc.
DATABASE_URL = os.environ.get("DATABASE_URL")
if DATABASE_URL:
    DATABASES = {
        "default": dj_database_url.config(
            default=DATABASE_URL,
            conn_max_age=60,
            ssl_require=True,
        )
    }
else:
    DB_PATH = os.environ.get("NOORQURAN_DB_PATH") or str(BASE_DIR / "db.sqlite3")
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": DB_PATH,
        }
    }

AUTH_USER_MODEL = "academy.User"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
     "OPTIONS": {"min_length": 6}},
]

# --- Realtime -------------------------------------------------------------
# Local: in-process, no Redis server. Vercel/multi-instance: hosted Redis so
# room/chat messages reach every function instance.
REDIS_URL = os.environ.get("REDIS_URL", "")
if REDIS_URL:
    CHANNEL_LAYERS = {
        "default": {
            "BACKEND": "channels_redis.core.RedisChannelLayer",
            "CONFIG": {"hosts": [REDIS_URL]},
        }
    }
else:
    CHANNEL_LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}

# DRF throttles use the default cache. With Redis it is shared by every
# function instance; without it (local dev) LocMemCache is sufficient.
if REDIS_URL:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": REDIS_URL,
        }
    }
else:
    CACHES = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
    }

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.TokenAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "review": "5/hour",
        "reset_request": "5/hour",
        "reset_confirm": "10/hour",
        "teacher_apply": "3/hour",
        "signup": "5/hour",
        "login": "10/hour",
        "child_add": "10/hour",
    },
}

# --- Password reset email -------------------------------------------------
# Brevo free tier: HTTPS API + one verified sender address, no domain needed.
# Set all three in Vercel (never commit the API key).
BREVO_API_KEY = os.environ.get("BREVO_API_KEY", "")
BREVO_SENDER_EMAIL = os.environ.get("BREVO_SENDER_EMAIL", "")
BREVO_SENDER_NAME = os.environ.get("BREVO_SENDER_NAME", "Noor-E-Quran")
BREVO_API_URL = os.environ.get("BREVO_API_URL", "https://api.brevo.com/v3/smtp/email")
try:
    RESET_CODE_MINUTES = max(5, int(os.environ.get("RESET_CODE_MINUTES", "15")))
except ValueError:
    RESET_CODE_MINUTES = 15

# --- Browser access -------------------------------------------------------
# The deployed Cloudflare frontend. Stored without a trailing slash because
# CORS/CSRF origins must be scheme://host (optionally :port).
FRONTEND_ORIGIN = "https://noorquran-frontend.safdar-isl08.workers.dev"

_cors = [o.strip().rstrip("/") for o in os.environ.get("CORS_ALLOWED_ORIGINS", "").split(",") if o.strip()]
if FRONTEND_ORIGIN not in _cors:
    _cors.append(FRONTEND_ORIGIN)
CORS_ALLOWED_ORIGINS = _cors

# django-cors-headers does not support wildcards in CORS_ALLOWED_ORIGINS.
# Use regexes for dynamic Cloudflare deployment hostnames.
_regexes = [r.strip() for r in os.environ.get("CORS_ALLOWED_ORIGIN_REGEXES", "").split(",") if r.strip()]
if ON_VERCEL:
    for _regex in (
        r"^https://[a-z0-9-]+\.pages\.dev$",
        r"^https://[a-z0-9-]+\.safdar-isl08\.workers\.dev$",
    ):
        if _regex not in _regexes:
            _regexes.append(_regex)
CORS_ALLOWED_ORIGIN_REGEXES = _regexes

CORS_ALLOW_ALL_ORIGINS = False

# CSRF only applies to cookie/session auth (the Django admin). Token-authenticated
# API calls do not need it, so wildcards are deliberately NOT used here: any
# other Vercel/Cloudflare app must not be able to submit an admin form.
# Extra exact origins can be added with CSRF_TRUSTED_ORIGINS in the environment.
_csrf_extra = [o.strip().rstrip("/") for o in
               os.environ.get("CSRF_TRUSTED_ORIGINS", "").split(",") if o.strip()]
CSRF_TRUSTED_ORIGINS = []
for _origin in (FRONTEND_ORIGIN, BACKEND_ORIGIN, PREVIEW_ORIGIN) + tuple(_cors) + tuple(_csrf_extra):
    if _origin not in CSRF_TRUSTED_ORIGINS:
        CSRF_TRUSTED_ORIGINS.append(_origin)

# HTTPS is terminated by Vercel. Trust its forwarded protocol header so
# Django does not redirect HTTPS requests back to HTTP.
if ON_VERCEL:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_SSL_REDIRECT = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
