import os

from .settings import *

# Configuration arrives as environment variables injected at deploy time
# from SSM Parameter Store (see serverless.yml). No .env file is baked into
# the image and no secret is copied by hand.
REGION = os.environ.get("REGION", "us-east-1")

# DEBUG is forced off outside local development: no environment
# variable can turn it on in a deployed environment.
DEBUG = False

LOCAL = False

SECRET_KEY = os.environ["DJANGO_SECRET_KEY"]

# Exact host only, never a wildcard: the Function URL host injected
# at deploy time (see the two-step flow in the README). A wildcard
# would accept any Function URL in the region as this site.
ALLOWED_HOSTS = [os.environ["DJANGO_ALLOWED_HOST"]]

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

# Hardening defaults for the public Function URL. The Function URL only
# serves HTTPS, so secure cookies, HSTS and the SSL redirect are free to
# enable. SECURE_PROXY_SSL_HEADER trusts the X-Forwarded-Proto header set
# by the Function URL front door, which is the only way in.
SECURE_SSL_REDIRECT = True
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
CSRF_TRUSTED_ORIGINS = [f"https://{ALLOWED_HOSTS[0]}"]
SECURE_HSTS_SECONDS = 31536000
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
# HSTS preload is not applicable: it requires submitting your own domain
# to the browser preload lists, and the default host is an AWS-owned
# lambda-url domain. Enable SECURE_HSTS_PRELOAD only with a custom domain
# you control, after reading the Django deployment checklist.
SILENCED_SYSTEM_CHECKS = ["security.W021"]
X_FRAME_OPTIONS = "DENY"

LOGGING["root"]["level"] = "INFO"
