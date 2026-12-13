"""Lambda entry point: HTTP requests plus management command invocations.

HTTP traffic from the Function URL goes to Django through serverless-wsgi.
A direct Lambda invocation (authenticated by the invoker's IAM credentials,
never reachable through the public Function URL) may instead run one of a
small allowlist of Django management commands, for example:

    {"management_command": "migrate"}

Arbitrary commands are never accepted: anything outside ALLOWED_COMMANDS is
rejected, and events that look like HTTP requests are always treated as HTTP.
"""

import io
import os

import serverless_wsgi
from django.core.management import call_command

from .wsgi import application

ALLOWED_COMMANDS = ("migrate", "collectstatic", "createsuperuser")


def _run_management_command(command):
    if command not in ALLOWED_COMMANDS:
        return {
            "statusCode": 400,
            "body": f"Management command not allowed: {command!r}. "
            f"Allowed commands: {', '.join(ALLOWED_COMMANDS)}.",
        }

    output = io.StringIO()
    if command == "createsuperuser":
        username = os.environ.get("DJANGO_SUPERUSER_USERNAME", "admin")
        email = os.environ.get("DJANGO_SUPERUSER_EMAIL", "admin@example.com")
        password = os.environ.get("DJANGO_SUPERUSER_PASSWORD")
        if not password:
            return {
                "statusCode": 500,
                "body": "DJANGO_SUPERUSER_PASSWORD is not set.",
            }
        from django.contrib.auth import get_user_model

        user_model = get_user_model()
        if user_model.objects.filter(username=username).exists():
            return {"statusCode": 200, "body": f"Superuser {username!r} already exists."}
        user_model.objects.create_superuser(
            username=username, email=email, password=password
        )
        return {"statusCode": 200, "body": f"Superuser {username!r} created."}

    call_command(command, interactive=False, stdout=output)
    return {"statusCode": 200, "body": output.getvalue()}


def handler(event, context):
    if (
        isinstance(event, dict)
        and "management_command" in event
        and "requestContext" not in event
        and "httpMethod" not in event
    ):
        return _run_management_command(event["management_command"])
    return serverless_wsgi.handle_request(application, event, context)
