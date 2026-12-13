import os

from .settings import *

# Configuration arrives as environment variables injected at deploy time
# from SSM Parameter Store (see serverless.yml). No .env file is baked into
# the image and no secret is copied by hand. S3 access uses the Lambda
# execution role, so there are no access keys to configure.
REGION = os.environ.get("REGION", "us-east-1")

DEBUG = os.environ.get("DEBUG", "0") == "1"

LOCAL = False

SECRET_KEY = os.environ["DJANGO_SECRET_KEY"]

ALLOWED_HOSTS = [os.environ.get("DJANGO_ALLOWED_HOST", f".lambda-url.{REGION}.on.aws")]

INSTALLED_APPS += ["storages"]

AWS_DEFAULT_REGION = REGION
AWS_STORAGE_BUCKET_NAME = os.environ["AWS_S3_BUCKET_NAME"]
AWS_S3_CUSTOM_DOMAIN = os.environ["AWS_S3_CUSTOM_DOMAIN"]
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
        "HOST": os.environ["RDS_POSTGRES_DB_HOST"],
        "NAME": os.environ["RDS_POSTGRES_DB_NAME"],
        "USER": os.environ["RDS_POSTGRES_DB_USER"],
        "PASSWORD": os.environ["RDS_POSTGRES_DB_PASSWORD"],
        "PORT": os.environ.get("DB_PORT", "5432"),
    }
}

LOGGING["root"]["level"] = "DEBUG" if DEBUG else "INFO"
