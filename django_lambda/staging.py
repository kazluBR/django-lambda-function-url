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

# Regional Function URL wildcard: any Function URL host in this
# region is accepted, so the first deploy works immediately, with no
# placeholder-host 400 and no manual redeploy once the real host is
# known. The trade-off is deliberate and documented in the README:
# another Function URL in the region pointing at this function would
# also pass the Host check, which is a low practical risk here
# because reaching this function still requires its own URL. Never
# widen this to "*" or another region. A custom domain is added as
# an exact host through DJANGO_ALLOWED_HOST; the old placeholder
# value is ignored so existing workflow variables keep working.
ALLOWED_HOSTS = [f".lambda-url.{REGION}.on.aws"]
CSRF_TRUSTED_ORIGINS = [f"https://*.lambda-url.{REGION}.on.aws"]
_custom_host = os.environ.get("DJANGO_ALLOWED_HOST", "").strip()
if _custom_host and _custom_host != "placeholder.invalid":
    ALLOWED_HOSTS.append(_custom_host)
    CSRF_TRUSTED_ORIGINS.append(f"https://{_custom_host}")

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
SECURE_HSTS_SECONDS = 31536000
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
# HSTS preload is not applicable: it requires submitting your own domain
# to the browser preload lists, and the default host is an AWS-owned
# lambda-url domain. Enable SECURE_HSTS_PRELOAD only with a custom domain
# you control, after reading the Django deployment checklist.
SILENCED_SYSTEM_CHECKS = ["security.W021"]
X_FRAME_OPTIONS = "DENY"

LOGGING["root"]["level"] = "INFO"
