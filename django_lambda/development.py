import environ
import os
import sys
from .settings import *

env = environ.Env()
env.read_env(str(BASE_DIR / ".env.development"))

REGION = os.environ.get("REGION", "us-east-1")

DEBUG = os.environ.get("DEBUG", "0") == "1"

LOCAL = False

SECRET_KEY = env("DJANGO_SECRET_KEY")

ALLOWED_HOSTS = [os.environ.get("DJANGO_ALLOWED_HOST", f".lambda-url.{REGION}.on.aws")]

MIDDLEWARE += ["whitenoise.middleware.WhiteNoiseMiddleware"]

STATIC_ROOT = BASE_DIR / "staticfiles"
WHITENOISE_STATIC_PREFIX = "/static/"

STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

MEDIA_URL = "/tmp/media/"  # just for don't throw an error, media will not persist
MEDIA_ROOT = "/tmp/media"  # just for don't throw an error, media will not persist

# Temporary local SQLite until the development database moves to EFS (Phase 2).
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": env("SQLITE_PATH", default=str(BASE_DIR / "db.sqlite3")),
        "TEST": {
            "NAME": BASE_DIR / "db.sqlite3",
        },
    }
}

if "test" in sys.argv:
    ALLOWED_HOSTS += ["testserver"]
    DATABASES["default"] = {
        "ENGINE": "django.db.backends.sqlite3",
    }

LOGGING["root"]["level"] = "DEBUG" if DEBUG else "INFO"
