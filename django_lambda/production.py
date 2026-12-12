import environ
import os
import sys
from .settings import *

env = environ.Env()
env.read_env(str(BASE_DIR / ".env.production"))

REGION = os.environ.get("REGION", "us-east-1")

DEBUG = os.environ.get("DEBUG", "0") == "1"

LOCAL = False

SECRET_KEY = env("DJANGO_SECRET_KEY")

ALLOWED_HOSTS = [os.environ.get("DJANGO_ALLOWED_HOST", f".lambda-url.{REGION}.on.aws")]

INSTALLED_APPS += ["storages"]

AWS_ACCESS_KEY_ID = env("AWS_S3_ACCESS_KEY")
AWS_SECRET_ACCESS_KEY = env("AWS_S3_ACCESS_SECRET")
AWS_DEFAULT_REGION = REGION

AWS_STORAGE_BUCKET_NAME = env("AWS_S3_BUCKET_NAME")
AWS_S3_CUSTOM_DOMAIN = env("AWS_S3_CUSTOM_DOMAIN")
AWS_DEFAULT_ACL = None
AWS_S3_OBJECT_PARAMETERS = {
    "CacheControl": "max-age=86400",
}

STORAGES = {
    "default": {
        "BACKEND": "django_lambda.utils.PublicMediaStorage",
    },
    "staticfiles": {
        "BACKEND": "storages.backends.s3.S3Storage",
        "OPTIONS": {
            "location": "static",
        },
    },
}
STATIC_URL = "https://%s/static/" % AWS_S3_CUSTOM_DOMAIN
MEDIA_URL = "https://%s/media/" % AWS_S3_CUSTOM_DOMAIN

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "HOST": env("RDS_POSTGRES_DB_HOST"),
        "NAME": env("RDS_POSTGRES_DB_NAME"),
        "USER": env("RDS_POSTGRES_DB_USER"),
        "PASSWORD": env("RDS_POSTGRES_DB_PASSWORD"),
        "PORT": env("DB_PORT", default="5432"),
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
