"""
Settings for the live server. The server runs with  DJANGO_SETTINGS_MODULE=config.settings_production
Secrets come from environment variables (/etc/garment/env), never from this file.
"""
import os
from pathlib import Path

from .settings import *  # noqa: F401,F403  (BASE_DIR, INSTALLED_APPS, MIDDLEWARE, TEMPLATES, ...)
from .settings import BASE_DIR


def _env(name, default=None, required=False):
    value = os.environ.get(name, default)
    if required and not value:
        raise RuntimeError(f"Please set {name} in /etc/garment/env")
    return value


DEBUG = False
SECRET_KEY = _env("DJANGO_SECRET_KEY", required=True)
ALLOWED_HOSTS = [h.strip() for h in _env("DJANGO_ALLOWED_HOSTS", required=True).split(",") if h.strip()]
CSRF_TRUSTED_ORIGINS = [f"https://{h}" for h in ALLOWED_HOSTS]

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": _env("DB_NAME", "garment"),
        "USER": _env("DB_USER", "garment"),
        "PASSWORD": _env("DB_PASSWORD", required=True),
        "HOST": _env("DB_HOST", "127.0.0.1"),
        "PORT": _env("DB_PORT", "5432"),
        "CONN_MAX_AGE": 60,
    }
}

STATIC_URL = "/static/"
STATIC_ROOT = Path(_env("STATIC_ROOT", str(BASE_DIR / "staticfiles")))
MEDIA_ROOT = Path(_env("MEDIA_ROOT", "/var/lib/garment/media"))   # scanned bills; back this up too
DATA_UPLOAD_MAX_MEMORY_SIZE = 20 * 1024 * 1024

# HTTPS (nginx terminates it and tells Django through X-Forwarded-Proto)
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_SSL_REDIRECT = True
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_AGE = 12 * 60 * 60            # staff are logged out after 12 hours
SECURE_HSTS_SECONDS = int(_env("HSTS_SECONDS", "3600"))   # raise to 31536000 once HTTPS is confirmed working
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"

# GST connection: 'mock' for testing, 'sandbox_co_in' for the real connection
GSP_PROVIDER = _env("GSP_PROVIDER", "mock")
GSP_SECRETS_FILE = _env("GSP_SECRETS_FILE", "/etc/garment/gsp_secrets.json")

# Errors go to the system journal:  journalctl -u garment
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": "WARNING"},
    "loggers": {"django": {"handlers": ["console"], "level": "WARNING", "propagate": False}},
}
