import io
import os
import tempfile
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from PIL import Image

from .models import Category


class HelloTest(TestCase):
    def setUp(self):
        self.client = Client()

    def test_default(self):
        response = self.client.get(reverse("app:hello"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["name"], "World")

    def test_resource(self):
        response = self.client.get(reverse("app:hello"), {"r": "test"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["name"], "test")


class CategoryShowcaseTest(TestCase):
    def test_empty_state(self):
        response = self.client.get(reverse("app:hello"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No categories yet")

    def test_lists_categories(self):
        Category.objects.create(name="Books", description="Reading list")
        Category.objects.create(name="Games")
        response = self.client.get(reverse("app:hello"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Books")
        self.assertContains(response, "Reading list")
        self.assertContains(response, "Games")
        self.assertNotContains(response, "No categories yet")


class CategoryImageUploadTest(TestCase):
    def test_image_upload(self):
        buffer = io.BytesIO()
        Image.new("RGB", (10, 10), color="red").save(buffer, format="PNG")
        upload = SimpleUploadedFile(
            "category.png", buffer.getvalue(), content_type="image/png"
        )

        storages = {
            "default": {
                "BACKEND": "django.core.files.storage.FileSystemStorage",
            },
            "staticfiles": {
                "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
            },
        }
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root, STORAGES=storages):
                category = Category.objects.create(name="Test", image=upload)

                self.assertTrue(category.image.name.startswith("categories/"))
                self.assertTrue(category.image.storage.exists(category.image.name))


class AdminLoginTest(TestCase):
    def test_admin_login(self):
        get_user_model().objects.create_superuser(
            username="admin",
            email="admin@example.com",
            password="test-password-123",
        )

        response = self.client.post(
            reverse("admin:login"),
            {"username": "admin", "password": "test-password-123", "next": "/admin/"},
        )

        self.assertRedirects(response, "/admin/")
        response = self.client.get(reverse("admin:index"))
        self.assertEqual(response.status_code, 200)


class ManagementCommandHandlerTest(TestCase):
    def test_rejects_command_outside_allowlist(self):
        from django_lambda.entrypoint import handler

        response = handler({"management_command": "shell"}, None)
        self.assertEqual(response["statusCode"], 400)

    def test_http_event_is_never_treated_as_management_command(self):
        from django_lambda.entrypoint import handler

        event = {
            "management_command": "migrate",
            "requestContext": {"http": {"method": "GET", "path": "/"}},
            "rawPath": "/",
            "headers": {"host": "testserver"},
        }
        with mock.patch(
            "django_lambda.entrypoint.serverless_wsgi.handle_request",
            return_value={"statusCode": 200},
        ) as handle:
            response = handler(event, None)
        handle.assert_called_once()
        self.assertEqual(response["statusCode"], 200)

    def test_createsuperuser_from_environment(self):
        from django_lambda.entrypoint import handler

        env = {
            "DJANGO_SUPERUSER_USERNAME": "root-admin",
            "DJANGO_SUPERUSER_EMAIL": "root@example.com",
            "DJANGO_SUPERUSER_PASSWORD": "test-password-123",
        }
        with mock.patch.dict(os.environ, env):
            response = handler({"management_command": "createsuperuser"}, None)
            again = handler({"management_command": "createsuperuser"}, None)
        self.assertEqual(response["statusCode"], 200)
        self.assertIn("created", response["body"])
        self.assertIn("already exists", again["body"])
        self.assertTrue(
            get_user_model().objects.filter(username="root-admin", is_superuser=True).exists()
        )


class DeploymentHardeningTest(TestCase):
    """Staging/production settings must stay closed by default."""

    def _load(self, module_name, env):
        import importlib
        import sys

        sys.modules.pop(module_name, None)
        with mock.patch.dict(os.environ, env):
            return importlib.import_module(module_name)

    def test_staging_and_production_defaults(self):
        common = {
            "DJANGO_SECRET_KEY": "test-secret-key",
            "DJANGO_ALLOWED_HOST": "placeholder.invalid",
            "AWS_S3_BUCKET_NAME": "test-bucket",
            "DEBUG": "1",
        }
        staging = self._load("django_lambda.staging", common)
        production = self._load(
            "django_lambda.production",
            {
                **common,
                "AWS_S3_CUSTOM_DOMAIN": "example.cloudfront.net",
                "RDS_POSTGRES_DB_HOST": "db.example.invalid",
                "RDS_POSTGRES_DB_NAME": "app",
                "RDS_POSTGRES_DB_USER": "admin",
                "RDS_POSTGRES_DB_PASSWORD": "test-password",
            },
        )
        for settings_module in (staging, production):
            # DEBUG cannot be turned on by environment variable.
            self.assertFalse(settings_module.DEBUG)
            # Regional Function URL wildcard, no placeholder host:
            # the first deploy works with no host configured.
            self.assertEqual(
                settings_module.ALLOWED_HOSTS,
                [".lambda-url.us-east-1.on.aws"],
            )
            self.assertEqual(
                settings_module.CSRF_TRUSTED_ORIGINS,
                ["https://*.lambda-url.us-east-1.on.aws"],
            )
            self.assertTrue(settings_module.SECURE_SSL_REDIRECT)
            self.assertTrue(settings_module.SESSION_COOKIE_SECURE)
            self.assertTrue(settings_module.CSRF_COOKIE_SECURE)
            self.assertGreater(settings_module.SECURE_HSTS_SECONDS, 0)

    def test_custom_host_is_added_as_exact_entry(self):
        staging = self._load(
            "django_lambda.staging",
            {
                "DJANGO_SECRET_KEY": "test-secret-key",
                "DJANGO_ALLOWED_HOST": "app.example.com",
                "AWS_S3_BUCKET_NAME": "test-bucket",
            },
        )
        self.assertEqual(
            staging.ALLOWED_HOSTS,
            [".lambda-url.us-east-1.on.aws", "app.example.com"],
        )
        self.assertEqual(
            staging.CSRF_TRUSTED_ORIGINS,
            [
                "https://*.lambda-url.us-east-1.on.aws",
                "https://app.example.com",
            ],
        )
