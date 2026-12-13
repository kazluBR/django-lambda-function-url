import os

from .settings import *

# Configuration arrives as environment variables injected at deploy time
# from SSM Parameter Store (see serverless.yml). No .env file is baked into
# the image and no secret is copied by hand.
REGION = os.environ.get("REGION", "us-east-1")

DEBUG = os.environ.get("DEBUG", "0") == "1"

LOCAL = False

SECRET_KEY = os.environ["DJANGO_SECRET_KEY"]

ALLOWED_HOSTS = [os.environ.get("DJANGO_ALLOWED_HOST", f".lambda-url.{REGION}.on.aws")]

INSTALLED_APPS += ["storages"]

MIDDLEWARE += ["whitenoise.middleware.WhiteNoiseMiddleware"]

STATIC_ROOT = BASE_DIR / "staticfiles"
WHITENOISE_STATIC_PREFIX = "/static/"

# Media goes to S3 through the Lambda execution role (no access keys);
# static files are served by WhiteNoise from the image.
AWS_STORAGE_BUCKET_NAME = os.environ["AWS_S3_BUCKET_NAME"]
AWS_DEFAULT_REGION = REGION
AWS_DEFAULT_ACL = None
AWS_S3_OBJECT_PARAMETERS = {
    "CacheControl": "max-age=86400",
}

STORAGES = {
    "default": {
        "BACKEND": "django_lambda.utils.PublicMediaStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

# SQLite on EFS (mounted at /mnt/db by the Lambda fileSystemConfig):
# persistent staging for cents a month, with no database server.
# Rollback journal, never WAL: WAL needs shared memory between
# processes on the same host and does not work over NFS. The generous
# busy timeout plus IMMEDIATE transactions make concurrent writers
# queue instead of failing instantly, but locking over NFS is still
# imperfect: staging is for one person testing, not real traffic
# (see the staging limitation in the README).
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": os.environ.get("SQLITE_PATH", "/mnt/db/db.sqlite3"),
        "OPTIONS": {
            "timeout": 20,
            "transaction_mode": "IMMEDIATE",
            "init_command": (
                "PRAGMA journal_mode=DELETE;"
                "PRAGMA busy_timeout=20000;"
            ),
        },
    }
}

LOGGING["root"]["level"] = "DEBUG" if DEBUG else "INFO"
