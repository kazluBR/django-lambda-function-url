#!/usr/bin/env python3
"""Optional local integration harness based on the Floci AWS emulator.

This script is deliberately isolated from the real deploy path:

* it only ever talks to http://127.0.0.1:4566 with fake credentials;
* it works on disposable copies of the repository under local/.work,
  so the real Terraform and Serverless configuration is never edited;
* deleting the local/ directory removes the harness completely and
  does not affect deploying the template to AWS.

One run starts Floci, applies both Terraform environments against the
emulator, deploys both container functions with Serverless Framework,
exercises the Function URLs (hello view, Admin login, image upload to
emulated S3), and leaves everything running for manual testing by
default. A new run fast-cleans any previous disposable environment
first (Compose down, Floci sidecars, local/.work), so re-running
needs no manual teardown. Pass --no-keep for that same fast cleanup
at the end, --teardown to fast-clean a kept run, or --full-teardown
to also prove the Serverless remove and Terraform destroy path
(emptying each stage bucket first, so uploaded media and
collectstatic output cannot block the destroy).
See local/README.md for what this proves and what it does not prove.
"""

from __future__ import annotations

import argparse
import base64
import html as html_lib
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

ENDPOINT = "http://127.0.0.1:4566"
FAKE_ACCESS_KEY = "test"
FAKE_SECRET_KEY = "test"
REGION = "us-east-1"
STAGES = ("staging", "production")
# Emulated SSM parameter holding each stage bucket name. The
# parameter is a Terraform resource of the same stage, so it must
# be read before that stage is destroyed.
STAGE_BUCKET_PARAMETERS = {
    "staging": "/staging/bucket/storage",
    "production": "/production/bucket/storage",
}
FLOCI_IMAGE = "floci/floci:2.6.0"
SERVERLESS_LOCALSTACK_VERSION = "1.4.0"
BROWSER_PORTS = {"staging": 8000, "production": 8001}
BROWSER_PROXIES: dict[str, str] = {}
HARNESS_NETWORK = "django-lambda-floci_default"
# Same pinned image as the browser proxies; reused for one-shot
# network probes from inside the Compose network.
PROBE_IMAGE = "python:3.13.7-alpine3.22"

LOCAL_DIR = Path(__file__).resolve().parent
ROOT = LOCAL_DIR.parent
SERVERLESS_FILE = ROOT / "serverless.yml"
WORK = LOCAL_DIR / ".work"
APP_COPY = WORK / "app"
STATE_FILE = WORK / "state.json"
LOG_FILE = WORK / "harness.log"
SSM_METADATA_FILE = WORK / "ssm-resolution.json"
SSM_REFERENCE_RE = re.compile(r"\$\{ssm:(/[A-Za-z0-9_.\-/]+)\}")
SSM_ANY_REFERENCE_RE = re.compile(r"\$\{ssm:([^}]+)\}")

# Values pre-resolved from emulated SSM for Serverless child processes.
# They live only in memory and in those children's environment: never in
# the disposable serverless.yml, the harness log, or the repository.
RESOLVED_SSM_ENV: dict[str, str] = {}

# 1x1 PNG used for the Admin upload check. Floci's Function URL
# event handling corrupts binary multipart bodies, so file parts
# travel base64-encoded (marked X-Floci-Base64) from the harness
# client and the browser proxy, and the disposable-copy entry point
# reconstructs the original bytes before Django. That simulates
# binary transport; Floci's own binary handling is not proven (see
# local/README.md).
PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
)
BASE64_PART_HEADER = b"X-Floci-Base64: 1"
MAX_MULTIPART_BODY = 4_500_000


def encode_multipart_file_parts(body: bytes, boundary: str) -> bytes:
    """Base64-encode file parts for Floci text body handling.

    Mirrors local/browser_proxy.py: non-file fields stay
    byte-identical, each file part gains an X-Floci-Base64 header,
    and the disposable-copy entry point reconstructs the original
    multipart body before Django.
    """
    if len(body) > MAX_MULTIPART_BODY:
        raise HarnessError("Multipart upload body is too large.")
    delimiter = b"--" + boundary.encode("ascii")
    segments = body.split(delimiter)
    if len(segments) < 3 or not segments[-1].startswith(b"--"):
        raise HarnessError("Could not parse the multipart upload body.")
    changed = False
    for index in range(1, len(segments) - 1):
        segment = segments[index]
        if not segment.startswith(b"\r\n") or not segment.endswith(b"\r\n"):
            raise HarnessError("Could not parse the multipart upload body.")
        inner = segment[2:-2]
        header_end = inner.find(b"\r\n\r\n")
        if header_end < 0:
            continue
        headers, content = inner[:header_end], inner[header_end + 4:]
        filename = re.search(
            rb'filename\*?=(?:"([^"]*)"|([^;\r\n]*))', headers, re.I
        )
        if not filename or not (filename.group(1) or filename.group(2)):
            continue
        segments[index] = (
            b"\r\n" + headers + b"\r\n" + BASE64_PART_HEADER
            + b"\r\n\r\n" + base64.b64encode(content) + b"\r\n"
        )
        changed = True
    if not changed:
        raise HarnessError("Multipart upload body has no file part.")
    return delimiter.join(segments)


class HarnessError(RuntimeError):
    pass


def log(message: str) -> None:
    line = f"[floci-harness] {message}"
    print(line, flush=True)
    WORK.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def safe_text(text: object, limit: int | None = None) -> str:
    """Return diagnostic text with secrets and form values scrubbed.

    Failure messages and response-body snippets are written to
    harness.log, the artifact users paste into bug reports. Resolved
    SSM values, passwords, cookies, CSRF tokens, and HTML form values
    must therefore never survive into that text.
    """

    result = str(text)
    for name, value in RESOLVED_SSM_ENV.items():
        # Only secret-shaped parameters are scrubbed by value. Plain
        # configuration values (usernames such as the RDS master user
        # "admin", bucket names, hosts) also live in this mapping, and
        # replacing them everywhere would redact ordinary words from
        # diagnostic paths such as /admin/login/.
        if len(value) >= 4 and any(
            marker in name for marker in ("PASSWORD", "SECRET", "TOKEN", "KEY")
        ):
            result = result.replace(value, "[redacted]")
    result = re.sub(
        r"(?i)\b(password|passwd|secret|token|sessionid|csrftoken)"
        r"(\s*[=:]\s*)[^\s&;,<\"']+",
        r"\1\2[redacted]",
        result,
    )
    result = re.sub(
        r"(?i)(\bvalue\s*=\s*)([\"'])(.*?)\2",
        r"\1\2[redacted]\2",
        result,
        flags=re.DOTALL,
    )
    result = " ".join(result.split())
    if limit is not None and len(result) > limit:
        result = result[:limit] + "..."
    return result


def log_failure(error: BaseException) -> None:
    """Write the final failure to harness.log as well as stderr.

    The log file is what users send when a run fails, so the reason
    must be in it even when the terminal scrollback is gone. If the
    log itself cannot be written, stderr still gets the message.
    """

    message = f"FAILED: {type(error).__name__}: {safe_text(error)}"
    try:
        log(message)
        log(
            "Full log: local/.work/harness.log. If reporting this, "
            "send that file; it includes the FAILED line above."
        )
    except Exception:
        pass
    print(f"\n[floci-harness] {message}", file=sys.stderr)
    print(
        "[floci-harness] Full log: local/.work/harness.log. "
        "If reporting this, send that file; it includes the FAILED "
        "line above.",
        file=sys.stderr,
    )


def guard_environment() -> None:
    """Fail before any call if the target is not the local emulator.

    Inherited AWS endpoint variables pointing anywhere else abort the
    run. Child processes additionally receive a sanitized environment
    (see child_env), so real credentials or profiles from the host
    shell can never leak into Terraform, Serverless or the AWS CLI.
    """
    if ENDPOINT != "http://127.0.0.1:4566":
        raise HarnessError(f"Refusing non-loopback endpoint: {ENDPOINT}")
    for name, value in os.environ.items():
        if name.startswith("AWS_ENDPOINT_URL") and value and value != ENDPOINT:
            raise HarnessError(
                f"{name} is set to {value!r}. Unset it (or point it at "
                f"{ENDPOINT}) so the harness cannot reach real AWS."
            )
    if FAKE_ACCESS_KEY != "test" or FAKE_SECRET_KEY != "test":
        raise HarnessError("Harness credentials must stay fake (test/test).")


def child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("AWS_", "FLOCI_SSM_", "LOCALSTACK_"))
        and key
        not in {
            # A host exported in the developer shell must not leak
            # into the deploy: the wildcard alone has to suffice.
            "DJANGO_ALLOWED_HOST",
            "TF_VAR_aws_profile",
            "EDGE_PORT",
            "USE_SSL",
            "BUCKET_MARKER_LOCAL",
            "LAMBDA_MOUNT_CWD",
            "IMAGE_NAME",
        }
    }
    env.update(
        {
            "AWS_ACCESS_KEY_ID": FAKE_ACCESS_KEY,
            "AWS_SECRET_ACCESS_KEY": FAKE_SECRET_KEY,
            "AWS_DEFAULT_REGION": REGION,
            "AWS_REGION": REGION,
            "AWS_ENDPOINT_URL": ENDPOINT,
            "AWS_EC2_METADATA_DISABLED": "true",
            # Point config files at a nonexistent path so a host AWS
            # profile can never be picked up implicitly.
            "AWS_CONFIG_FILE": str(WORK / "no-aws-config"),
            "AWS_SHARED_CREDENTIALS_FILE": str(WORK / "no-aws-credentials"),
            "TF_IN_AUTOMATION": "1",
            "TF_INPUT": "0",
            "CHECKPOINT_DISABLE": "1",
            "SLS_TELEMETRY_DISABLED": "1",
        }
    )
    if extra:
        env.update(extra)
    return env


def run(
    command: list[str],
    cwd: Path | None = None,
    extra_env: dict[str, str] | None = None,
    check: bool = True,
    capture: bool = False,
    sensitive: bool = False,
) -> subprocess.CompletedProcess[str]:
    log("$ " + " ".join(command))
    executable = shutil.which(command[0]) or command[0]
    argv = [executable, *command[1:]]
    if os.name == "nt" and executable.lower().endswith((".cmd", ".bat")):
        # npm/npx are batch shims on Windows and cannot be started
        # directly by CreateProcess.
        argv = [os.environ.get("COMSPEC", "cmd.exe"), "/c", *argv]
    process = subprocess.Popen(
        argv,
        cwd=str(cwd) if cwd else None,
        env=child_env(extra_env),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    collected: list[str] = []
    WORK.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a", encoding="utf-8") as handle:
        assert process.stdout is not None
        for line in process.stdout:
            collected.append(line)
            if not capture:
                # Captured output is deliberately not copied to the log:
                # SSM lookups return decrypted values, and the log is the
                # artifact users paste into bug reports.
                handle.write(line)
                print(line, end="", flush=True)
    result = subprocess.CompletedProcess(
        command, process.wait(), stdout="".join(collected)
    )
    if check and result.returncode != 0:
        detail = ""
        if capture and result.stdout and not sensitive:
            detail = "\n" + "\n".join(result.stdout.splitlines()[-30:])
        raise HarnessError(
            f"Command failed ({result.returncode}): {' '.join(command)}{detail}"
        )
    return result


def tool_version(command: list[str]) -> str:
    result = run(command, capture=True, check=False)
    if result.returncode != 0:
        raise HarnessError(
            f"Required tool not working: {' '.join(command)}. "
            "See local/README.md prerequisites."
        )
    return (result.stdout or "").strip().splitlines()[0]


def check_docker() -> None:
    log("  " + tool_version(["docker", "--version"]))
    log("  " + tool_version(["docker", "compose", "version"]))
    info = run(["docker", "info"], capture=True, check=False)
    if info.returncode != 0:
        raise HarnessError(
            "Docker daemon is not reachable. Start Docker Desktop (or "
            "the Docker service) and re-run."
        )


def check_prerequisites() -> None:
    log("Checking prerequisites")
    check_docker()
    terraform = tool_version(["terraform", "version"])
    log("  " + terraform)
    match = re.search(r"Terraform v(\d+)\.(\d+)\.(\d+)", terraform)
    if not match or not (1, 11) <= (int(match.group(1)), int(match.group(2))) < (2, 0):
        raise HarnessError("Terraform >= 1.11.0, < 2.0.0 is required.")
    node = tool_version(["node", "--version"])
    log("  node " + node)
    if not re.match(r"v22\.", node):
        raise HarnessError("Node.js 22 LTS is required (see package.json engines).")
    log("  npm " + tool_version(["npm", "--version"]))
    log("  " + tool_version(["aws", "--version"]))
    log(f"  python {sys.version.split()[0]}")
    if sys.version_info < (3, 11):
        raise HarnessError("Python 3.11+ is required to run the harness.")


def compose(
    *args: str,
    check: bool = True,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return run(
        ["docker", "compose", "-f", str(LOCAL_DIR / "compose.yaml"), *args],
        cwd=LOCAL_DIR,
        check=check,
        extra_env=extra_env,
    )


def port_in_use(port: int = 4566) -> bool:
    with socket.socket() as sock:
        sock.settimeout(1)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def aws_json(*args: str, sensitive: bool = False) -> dict:
    result = run(
        ["aws", "--endpoint-url", ENDPOINT, "--region", REGION, *args],
        capture=True,
        sensitive=sensitive,
    )
    return json.loads(result.stdout or "{}")


def _service_name() -> str:
    """Plain Serverless service name from the real serverless.yml."""
    for line in SERVERLESS_FILE.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^service:\s+(.+)$", line)
        if match:
            service = _yaml_scalar(match.group(1))
            if service and "${" not in service:
                return service
    raise HarnessError(
        "Could not read a plain service name from serverless.yml; "
        "the harness cannot derive the ECR repository names."
    )


def delete_stale_ecr_repositories() -> None:
    """Delete leftover Serverless ECR repositories in the emulator.

    The ECR registry sidecar keeps its data in a Docker volume that
    can survive fast cleanup, so a repository from a previous run
    may still exist when Serverless tries to create it again, and
    Floci's create-repository is not idempotent ("already exists in
    the registry"). Deleting the exact repositories Serverless
    would create (serverless-<service>-<stage>) before deploying
    makes a plain re-run idempotent. Emulator only: the endpoint is
    hard-coded loopback and credentials are the fake pair.
    """
    service = _service_name()
    for stage in STAGES:
        repository = f"serverless-{service}-{stage}"
        result = run(
            [
                "aws", "--endpoint-url", ENDPOINT, "--region", REGION,
                "ecr", "delete-repository",
                "--repository-name", repository, "--force",
                "--output", "json",
            ],
            capture=True,
            check=False,
        )
        if result.returncode == 0:
            log(f"  deleted stale emulated ECR repository {repository}")
        elif "RepositoryNotFoundException" in (result.stdout or ""):
            log(f"  no stale emulated ECR repository {repository}")
        else:
            detail = "\n".join((result.stdout or "").splitlines()[-10:])
            raise HarnessError(
                f"Could not delete stale emulated ECR repository "
                f"{repository}: {detail}"
            )


def wait_for_floci() -> None:
    log("Waiting for Floci to answer on " + ENDPOINT)
    deadline = time.time() + 180
    last_error = ""
    while time.time() < deadline:
        result = run(
            [
                "aws", "--endpoint-url", ENDPOINT, "--region", REGION,
                "sts", "get-caller-identity", "--output", "json",
            ],
            capture=True,
            check=False,
        )
        if result.returncode == 0:
            identity = json.loads(result.stdout or "{}")
            account = identity.get("Account", "")
            if account != "000000000000":
                raise HarnessError(
                    f"Unexpected account {account!r} at {ENDPOINT}; "
                    "refusing to continue against a non-emulator target."
                )
            log("Floci is up (emulated account 000000000000)")
            return
        last_error = (result.stdout or "").strip().splitlines()[-1:] or [""]
        time.sleep(3)
    raise HarnessError(f"Floci did not become ready in time: {last_error}")


def save_state(state: dict) -> None:
    WORK.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"applied": [], "deployed": []}


IGNORE = shutil.ignore_patterns(
    ".git", "node_modules", ".serverless", ".terraform",
    "terraform.tfstate*", "__pycache__", ".work", ".env", ".env.*",
)


FLOCI_ENTRYPOINT_SOURCE = '''\
"""Floci-only Lambda entry point, generated by local/harness.py.

This module exists only inside the disposable app copy under
local/.work; it is never committed to the template. It compensates
two Floci Function URL event quirks, then delegates to the real
template entry point unchanged:

* Floci strips the trailing slash from the request path (a real
  AWS Function URL preserves it), so Django would see PATH_INFO
  /admin/login instead of /admin/login/ and the Admin catch-all
  would redirect to the login page with next pointing at itself.
* Floci corrupts binary multipart bodies, so the harness client
  and browser proxy base64-encode file parts and mark them with an
  X-Floci-Base64 part header; reconstruct the original multipart
  bytes here. That simulates binary transport only.

Management-command invocations are unaffected.
"""

import base64
import binascii
import copy

from django_lambda.entrypoint import handler as _real_handler

_MAX_MULTIPART_BODY = 4_500_000
_MARKER = b"x-floci-base64:"


def _with_trailing_slash(path):
    if not isinstance(path, str) or path in ("", "/"):
        return path
    if path.endswith("/"):
        return path
    # Leave file-like paths (static assets, favicon.ico) untouched.
    if "." in path.rsplit("/", 1)[-1]:
        return path
    return path + "/"


def _boundary(content_type):
    for parameter in (content_type or "").split(";")[1:]:
        name, separator, value = parameter.partition("=")
        if separator and name.strip().lower() == "boundary":
            return value.strip().strip('"').encode("ascii", "ignore")
    return b""


def _decode_file_parts(body, boundary):
    """Return reconstructed multipart bytes, or None if unmarked."""
    delimiter = b"--" + boundary
    segments = body.split(delimiter)
    if len(segments) < 3 or not segments[-1].startswith(b"--"):
        return None
    changed = False
    for index in range(1, len(segments) - 1):
        segment = segments[index]
        if not segment.startswith(b"\\r\\n") or not segment.endswith(b"\\r\\n"):
            return None
        inner = segment[2:-2]
        header_end = inner.find(b"\\r\\n\\r\\n")
        if header_end < 0:
            continue
        headers, content = inner[:header_end], inner[header_end + 4:]
        lines = headers.split(b"\\r\\n")
        if not any(line.lower().startswith(_MARKER) for line in lines):
            continue
        try:
            decoded = base64.b64decode(
                b"".join(content.split()), validate=True
            )
        except (binascii.Error, ValueError):
            raise ValueError("malformed base64 file part")
        kept = [
            line for line in lines
            if not line.lower().startswith(_MARKER)
        ]
        segments[index] = (
            b"\\r\\n" + b"\\r\\n".join(kept) + b"\\r\\n\\r\\n"
            + decoded + b"\\r\\n"
        )
        changed = True
    return delimiter.join(segments) if changed else None


def _restore_multipart(event):
    headers = event.get("headers") or {}
    content_type = ""
    for name, value in headers.items():
        if name.lower() == "content-type":
            content_type = value or ""
            break
    if not content_type.lower().startswith("multipart/form-data"):
        return event
    boundary = _boundary(content_type)
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        try:
            raw = base64.b64decode(body, validate=True)
        except (binascii.Error, ValueError):
            return event
    elif isinstance(body, str):
        raw = body.encode("utf-8", "surrogateescape")
    else:
        raw = body
    if not boundary or len(raw) > _MAX_MULTIPART_BODY * 2:
        return event
    try:
        restored = _decode_file_parts(raw, boundary)
    except ValueError:
        return {
            "statusCode": 400,
            "headers": {"Content-Type": "text/plain; charset=utf-8"},
            "body": "Malformed base64 file part in Floci harness upload.",
            "isBase64Encoded": False,
        }
    if restored is None:
        return event
    if len(restored) > _MAX_MULTIPART_BODY:
        return {
            "statusCode": 413,
            "headers": {"Content-Type": "text/plain; charset=utf-8"},
            "body": "Multipart body too large for Floci harness upload.",
            "isBase64Encoded": False,
        }
    event["body"] = base64.b64encode(restored).decode("ascii")
    event["isBase64Encoded"] = True
    return event


def handler(event, context):
    if isinstance(event, dict) and (
        "requestContext" in event or "httpMethod" in event or "rawPath" in event
    ):
        # HTTP event: normalize a copy so the caller's event and any
        # management-command invocation stay exactly as delivered.
        event = copy.deepcopy(event)
        for key in ("rawPath", "path"):
            if key in event:
                event[key] = _with_trailing_slash(event[key])
        request_context = event.get("requestContext")
        if isinstance(request_context, dict):
            http = request_context.get("http")
            if isinstance(http, dict) and "path" in http:
                http["path"] = _with_trailing_slash(http["path"])
        event = _restore_multipart(event)
        if isinstance(event, dict) and event.get("statusCode") in (400, 413):
            return event
    return _real_handler(event, context)
'''

DOCKERFILES = ("Dockerfile.staging", "Dockerfile.production")
REAL_HANDLER_CMD = 'CMD ["django_lambda.entrypoint.handler"]'
FLOCI_HANDLER_CMD = 'CMD ["floci_entrypoint.handler"]'


def install_floci_entrypoint_copy() -> None:
    """Point only the disposable image builds at the Floci wrapper.

    The template functions are container images, so the Lambda
    handler is the Dockerfile CMD, not a serverless.yml property.
    The wrapper module is written into the app copy and both copied
    Dockerfiles are patched to copy it into the image and use it as
    CMD. The real Dockerfiles, serverless.yml, and
    django_lambda/entrypoint.py must stay byte-identical; that is
    verified here, and a missing anchor fails the run clearly
    instead of silently deploying without the workaround.
    """
    real_files = [
        ROOT / name for name in (*DOCKERFILES, "serverless.yml")
    ] + [ROOT / "django_lambda" / "entrypoint.py"]
    real_before = {path: path.read_bytes() for path in real_files}
    (APP_COPY / "floci_entrypoint.py").write_text(
        FLOCI_ENTRYPOINT_SOURCE, encoding="utf-8"
    )
    # Copy-only boto3 config: path-style S3 addressing against the
    # emulator endpoint, so uploads need no bucket-subdomain DNS.
    (APP_COPY / "floci-aws-config").write_text(
        "[default]\n"
        "region = us-east-1\n"
        "s3 =\n"
        "    addressing_style = path\n",
        encoding="utf-8",
    )
    for name in DOCKERFILES:
        path = APP_COPY / name
        text = path.read_text(encoding="utf-8")
        copy_anchor = "COPY manage.py .\n"
        if text.count(copy_anchor) != 1 or text.count(REAL_HANDLER_CMD) != 1:
            raise HarnessError(
                f"Could not find the expected COPY/CMD anchors in the "
                f"disposable {name} copy; refusing to guess how to "
                "install the Floci entry point wrapper."
            )
        text = text.replace(
            copy_anchor,
            copy_anchor
            + "# Local Floci harness only: entry point wrapper.\n"
            + "COPY floci_entrypoint.py .\n"
            + "COPY floci-aws-config .\n",
            1,
        )
        text = text.replace(REAL_HANDLER_CMD, FLOCI_HANDLER_CMD, 1)
        path.write_text(text, encoding="utf-8")
    if any(path.read_bytes() != real_before[path] for path in real_files):
        raise HarnessError(
            "Real template files changed while preparing the disposable "
            "copy; aborting."
        )
    log(
        "  Floci entry point wrapper (trailing slash + base64 "
        "multipart) installed in the disposable copy only"
    )


def prepare_copies() -> None:
    log("Preparing disposable copies under local/.work")
    if APP_COPY.exists():
        shutil.rmtree(APP_COPY)
    shutil.copytree(ROOT, APP_COPY, ignore=IGNORE)
    if SSM_METADATA_FILE.exists():
        SSM_METADATA_FILE.unlink()
    RESOLVED_SSM_ENV.clear()
    patch_serverless_copy()
    patch_settings_copy()
    install_floci_entrypoint_copy()
    for stage in STAGES:
        prepare_terraform_copy(stage)


def patch_serverless_copy() -> None:
    """Redirect every Serverless AWS client to Floci in the copy.

    Serverless Framework v3 has no supported provider.endpoint setting:
    it warns that the property is unrecognized and its deploy clients
    ignore AWS_ENDPOINT_URL. The harness therefore installs the exact
    serverless-localstack plugin version below only in the disposable
    copy (see install_serverless_localstack) and enables it for both
    stages with autostart disabled. With autostart off the plugin only
    reconfigures the framework AWS SDK endpoints to the loopback
    emulator; it does not start LocalStack and needs no auth token.
    The ${ssm:...} references are still removed separately by
    resolve_ssm_references() before any sls command. The real
    serverless.yml and package files are never modified.
    """
    path = APP_COPY / "serverless.yml"
    text = path.read_text(encoding="utf-8")
    if "serverless-localstack" in text or "localstack:" in text:
        raise HarnessError("serverless.yml already configures localstack; aborting.")
    if re.search(r"(?m)^\s+endpoint\s*:", text):
        raise HarnessError("serverless.yml already defines an endpoint; aborting.")
    custom_marker = "custom:\n"
    if custom_marker not in text:
        raise HarnessError("Could not find custom section in serverless.yml.")
    localstack_config = (
        "  # Local Floci harness only: redirect every Serverless AWS\n"
        "  # client to the loopback emulator. Autostart stays off, so\n"
        "  # no LocalStack container or auth token is involved.\n"
        "  localstack:\n"
        "    stages: [staging, production]\n"
        "    host: http://127.0.0.1\n"
        "    edgePort: 4566\n"
        "    autostart: false\n"
    )
    text = text.replace(custom_marker, custom_marker + localstack_config, 1)
    plugins_marker = "plugins:\n"
    if plugins_marker not in text:
        raise HarnessError("Could not find plugins section in serverless.yml.")
    text = text.replace(
        plugins_marker,
        plugins_marker
        + "  - serverless-localstack # local Floci harness only; first on purpose\n",
        1,
    )
    # S3 from inside the Lambda container: django-storages/boto3 in
    # the function must reach the emulator, not real AWS and not the
    # container's own loopback. Floci runs as the Compose service
    # "floci" (FLOCI_HOSTNAME in local/compose.yaml), attaches Lambda
    # containers to the Compose network, and injects its own
    # AWS_ENDPOINT_URL; pin the same reachable endpoint, fake
    # credentials, and metadata-off explicitly in the copy so the
    # upload/collectstatic path does not depend on injection details
    # of the pinned emulator version. AWS_CONFIG_FILE points at a
    # copy-only boto3 config forcing path-style S3 addressing, so no
    # bucket-subdomain DNS is needed. Real serverless.yml untouched.
    region_anchor = "      REGION: ${self:provider.region}\n"
    if text.count(region_anchor) != 2:
        raise HarnessError(
            "Could not find both ENVIRONMENT REGION anchors in "
            "serverless.yml; refusing to guess where to inject the "
            "emulator endpoint for the Lambda containers."
        )
    emulator_env = (
        "      # Local Floci harness only: S3 from inside Lambda.\n"
        "      AWS_ENDPOINT_URL: http://floci:4566\n"
        "      AWS_ENDPOINT_URL_S3: http://floci:4566\n"
        "      AWS_ACCESS_KEY_ID: test\n"
        "      AWS_SECRET_ACCESS_KEY: test\n"
        "      AWS_REGION: us-east-1\n"
        "      AWS_DEFAULT_REGION: us-east-1\n"
        "      AWS_EC2_METADATA_DISABLED: 'true'\n"
        "      AWS_CONFIG_FILE: /var/task/floci-aws-config\n"
    )
    text = text.replace(region_anchor, region_anchor + emulator_env)
    # No host is injected anywhere: the settings carry the regional
    # Function URL wildcard (suffix adapted to the emulator in
    # patch_settings_copy), so the single deploy must already serve
    # traffic, exactly like the first real deploy.
    path.write_text(text, encoding="utf-8")


def patch_settings_copy() -> None:
    """Adapt the wildcard suffix to the emulator, in the copy only.

    Real Function URL hosts end in .lambda-url.<region>.on.aws, but
    Floci generates .lambda-url.<region>.floci, so the production
    wildcard can never match the emulated host. The disposable copy
    swaps only that suffix in both settings modules and in the
    test expectations that assert it, because the Dockerfiles run
    the test suite during the image build; the wildcard logic, the
    single deploy, and the no-host-injected flow stay exactly what
    the real first deploy runs. Real files are verified
    byte-identical, and a missing anchor fails clearly instead of
    silently deploying a settings module the harness did not adapt.
    """
    anchors = (
        'f".lambda-url.{REGION}.on.aws"',
        'f"https://*.lambda-url.{REGION}.on.aws"',
    )
    for stage in STAGES:
        real = ROOT / "django_lambda" / f"{stage}.py"
        real_before = real.read_bytes()
        path = APP_COPY / "django_lambda" / f"{stage}.py"
        text = path.read_text(encoding="utf-8")
        for anchor in anchors:
            if text.count(anchor) != 1:
                raise HarnessError(
                    f"Could not find the regional wildcard anchor "
                    f"{anchor} in the disposable {stage} settings "
                    "copy; refusing to guess how to adapt it to the "
                    "emulator host suffix."
                )
            text = text.replace(anchor, anchor.replace(".on.aws", ".floci"), 1)
        path.write_text(text, encoding="utf-8")
        if real.read_bytes() != real_before:
            raise HarnessError(
                "Real settings changed while preparing the disposable "
                "copy; aborting."
            )
    # The image build runs the test suite, whose hardening tests
    # assert the production suffix; adapt those expectations in the
    # copy too, or the build fails on the suffix swap above.
    real_tests = ROOT / "app" / "tests.py"
    real_tests_before = real_tests.read_bytes()
    tests_path = APP_COPY / "app" / "tests.py"
    tests_text = tests_path.read_text(encoding="utf-8")
    expected = ".lambda-url.us-east-1.on.aws"
    if tests_text.count(expected) != 4:
        raise HarnessError(
            "Could not find the four regional wildcard expectations "
            "in the disposable app/tests.py copy; refusing to guess "
            "how to adapt them to the emulator host suffix."
        )
    tests_path.write_text(
        tests_text.replace(expected, ".lambda-url.us-east-1.floci"),
        encoding="utf-8",
    )
    if real_tests.read_bytes() != real_tests_before:
        raise HarnessError(
            "Real tests changed while preparing the disposable "
            "copy; aborting."
        )
    log(
        "  Regional wildcard suffix adapted to the emulator "
        "(.lambda-url.<region>.floci) in the disposable copy only"
    )


def ssm_parameter(name: str) -> dict:
    """Read one parameter from emulated SSM through the loopback CLI."""
    data = aws_json(
        "ssm", "get-parameter", "--name", name,
        "--with-decryption", "--output", "json",
        sensitive=True,
    )
    parameter = data.get("Parameter") or {}
    if parameter.get("Name") != name or "Value" not in parameter:
        raise HarnessError(f"Unexpected SSM response for parameter {name}.")
    return parameter


def ssm_env_name(name: str, index: int | None = None) -> str:
    base = re.sub(r"[^A-Z0-9]+", "_", name.upper()).strip("_")
    suffix = "" if index is None else f"_{index}"
    return f"FLOCI_SSM_{base}{suffix}"


def fetch_ssm_env(
    names: list[str], expected: list[dict] | None = None
) -> tuple[dict[str, str], list[dict]]:
    """Fetch SSM values from Floci and map them to child-env names.

    The returned metadata contains only parameter names, types and
    StringList item counts. Values are returned separately and must
    never be logged or written to disk by the caller.
    """
    expected_by_name = {item["name"]: item for item in expected or []}
    env: dict[str, str] = {}
    metadata: list[dict] = []
    for name in names:
        if not name.startswith("/") or any(c in name for c in " \t~"):
            raise HarnessError(
                f"Unsupported SSM reference in serverless.yml: {name!r}. "
                "The harness only pre-resolves plain ${ssm:/path} references."
            )
        parameter = ssm_parameter(name)
        parameter_type = parameter.get("Type", "")
        value = str(parameter["Value"])
        if parameter_type == "StringList":
            values = [item for item in value.split(",") if item]
            if not values:
                raise HarnessError(f"SSM StringList {name} is empty.")
            for index, item in enumerate(values):
                env[ssm_env_name(name, index)] = item
            count = len(values)
        elif parameter_type in {"String", "SecureString"}:
            env[ssm_env_name(name)] = value
            count = 1
        else:
            raise HarnessError(
                f"Unsupported SSM type {parameter_type!r} for {name}."
            )
        item_metadata = {"name": name, "type": parameter_type, "count": count}
        if name in expected_by_name and expected_by_name[name] != item_metadata:
            raise HarnessError(
                f"SSM parameter {name} changed shape since deploy; "
                "refusing to guess how to tear down."
            )
        metadata.append(item_metadata)
    return env, metadata


def wait_for_rds_proxy(address: str, port: int) -> None:
    """Wait until the RDS proxy accepts TCP inside the Compose network.

    The proxy range is not published on the host, so probe from a
    one-shot container attached to the harness network, the same
    vantage point the Lambda container will use.
    """
    probe = (
        "import socket, sys; "
        "sock = socket.socket(); sock.settimeout(2); "
        "sys.exit(sock.connect_ex((sys.argv[1], int(sys.argv[2]))))"
    )
    deadline = time.time() + 180
    while time.time() < deadline:
        result = run(
            [
                "docker", "run", "--rm",
                "--network", HARNESS_NETWORK,
                PROBE_IMAGE, "python", "-c", probe,
                address, str(port),
            ],
            capture=True,
            check=False,
        )
        if result.returncode == 0:
            log(f"  RDS proxy {address}:{port} accepts TCP in the "
                "Compose network")
            return
        time.sleep(3)
    raise HarnessError(
        f"Emulated RDS proxy {address}:{port} did not accept TCP "
        "connections inside the Compose network in time."
    )


def configure_rds_proxy_copy() -> None:
    """Point production Django at Floci's RDS proxy port, copy only.

    Terraform stores only the DB address in SSM
    (/production/database/endpoint); Django reads the port from
    DB_PORT, defaulting to 5432. Floci does not serve PostgreSQL on
    5432: each DB instance is proxied on a port in the 7001-7099
    range, advertised host "floci" via
    FLOCI_SERVICES_RDS_ENDPOINT_HOST so the address resolves inside
    the Lambda container. The range is not published on the host
    (Windows reserves parts of it in Hyper-V excluded port ranges,
    so binding it fails); only the Lambda container needs it, over
    the Compose network. Discover the real proxy port from
    DescribeDBInstances, wait until it accepts TCP from inside that
    network, and inject DB_PORT into the disposable serverless.yml
    production environment. The real template keeps the 5432
    default a real RDS endpoint needs.
    """
    data = aws_json("rds", "describe-db-instances", "--output", "json")
    instances = data.get("DBInstances") or []
    candidates = [
        item for item in instances
        if str(item.get("Engine", "")).startswith("postgres")
    ]
    production = [
        item for item in candidates
        if "production" in str(item.get("DBInstanceIdentifier", ""))
    ]
    chosen = production or candidates
    if len(chosen) != 1:
        raise HarnessError(
            "Expected exactly one emulated production PostgreSQL "
            f"instance, found {len(chosen)}; cannot discover the "
            "Floci RDS proxy port."
        )
    endpoint = chosen[0].get("Endpoint") or {}
    address = str(endpoint.get("Address") or "")
    port = endpoint.get("Port")
    if not address or not isinstance(port, int) or not 7001 <= port <= 7099:
        raise HarnessError(
            f"Unexpected emulated RDS endpoint {address!r}:{port!r}; "
            "expected a proxy port in the 7001-7099 range."
        )
    log(
        f"Emulated production RDS endpoint: {address}:{port} "
        "(Floci proxy port, not 5432)"
    )
    wait_for_rds_proxy(address, port)
    path = APP_COPY / "serverless.yml"
    text = path.read_text(encoding="utf-8")
    if "DB_PORT:" in text:
        raise HarnessError(
            "Disposable serverless.yml already defines DB_PORT; aborting."
        )
    anchor = re.compile(r"(?m)^(      RDS_POSTGRES_DB_HOST: .*\n)")
    if len(anchor.findall(text)) != 1:
        raise HarnessError(
            "Could not find the production RDS_POSTGRES_DB_HOST anchor "
            "in the disposable serverless.yml; refusing to guess "
            "where to inject the Floci RDS proxy port."
        )
    text = anchor.sub(
        r"\1"
        "      # Local Floci harness only: RDS proxy port (7001-7099),\n"
        "      # discovered from DescribeDBInstances. Real RDS uses 5432.\n"
        f"      DB_PORT: '{port}'\n",
        text,
        count=1,
    )
    path.write_text(text, encoding="utf-8")
    log("  DB_PORT injected into the disposable copy only")


def start_browser_proxy(stage: str, host: str) -> None:
    """Start the loopback browser proxy for one stage, best effort.

    Manual-testing convenience only: a proxy failure (for example
    port 8000 already in use) warns and leaves the harness checks
    unaffected. The proxy is a Compose profile service, so it
    persists after the harness exits with keep and is removed by
    cleanup's compose down.
    """
    port = BROWSER_PORTS[stage]
    if port_in_use(port):
        log(
            f"  WARNING: 127.0.0.1:{port} is already in use; "
            f"{stage} browser proxy not started"
        )
        return
    env_name = f"FLOCI_BROWSER_{stage.upper()}_HOST"
    extra_env = {env_name: host}
    if stage == "staging":
        # Staging media previews are signed S3 URLs against the
        # emulator endpoint host (floci:4566), which a browser
        # cannot resolve, so the staging proxy also needs the
        # bucket to rewrite those URLs and serve /media/ from
        # emulated S3. Best effort like the proxy itself: without
        # it uploads still work, previews just do not render.
        try:
            extra_env["FLOCI_BROWSER_STAGING_BUCKET"] = ssm_value(STAGE_BUCKET_PARAMETERS["staging"])
        except Exception as error:
            log(
                "  WARNING: could not read staging bucket from "
                "emulated SSM; browser media previews may not "
                f"load: {type(error).__name__}: {safe_text(error)}"
            )
    if stage == "production":
        # Production STATIC_URL/MEDIA_URL point at the emulated
        # CloudFront domain, which serves nothing locally, so the
        # production proxy also needs the bucket and that host to
        # rewrite those URLs and serve /static/ and /media/ from
        # emulated S3. Best effort like the proxy itself: without
        # them the Admin still works, just unstyled.
        try:
            extra_env["FLOCI_BROWSER_PRODUCTION_BUCKET"] = ssm_value(STAGE_BUCKET_PARAMETERS["production"])
            extra_env["FLOCI_BROWSER_PRODUCTION_CLOUDFRONT_HOST"] = (
                ssm_value("/production/cloudfront/url").strip("/")
            )
        except Exception as error:
            log(
                "  WARNING: could not read production bucket/"
                "CloudFront host from emulated SSM; browser Admin "
                f"statics may not load: {type(error).__name__}: "
                f"{safe_text(error)}"
            )
    result = compose(
        "--profile", "browser", "up", "-d", f"browser-{stage}",
        check=False,
        extra_env=extra_env,
    )
    if result.returncode != 0:
        log(
            f"  WARNING: {stage} browser proxy failed to start; "
            "manual access stays curl-only (see local/README.md)"
        )
        return
    BROWSER_PROXIES[stage] = f"http://127.0.0.1:{port}"
    log(f"  {stage} browser proxy: http://127.0.0.1:{port}/admin/")



def resolve_ssm_references() -> None:
    """Remove every ${ssm:...} reference from the disposable copy.

    Serverless Framework v3 resolves ${ssm:...} with an SSM client that
    ignores AWS_ENDPOINT_URL, so leaving a
    reference in the copy would send fake credentials to real AWS.
    Instead, the harness reads the parameters itself through the AWS
    CLI pinned to the loopback endpoint, rewrites the copy to read
    ${env:FLOCI_SSM_...} placeholders, and passes the values only in
    the Serverless child process environment. StringList parameters
    become YAML lists of placeholders, preserving subnetIds as a list.
    """
    path = APP_COPY / "serverless.yml"
    if not path.exists():
        raise HarnessError("Disposable serverless.yml copy is missing.")
    text = path.read_text(encoding="utf-8")
    unsupported = [
        name
        for name in SSM_ANY_REFERENCE_RE.findall(text)
        if name != "..." and not SSM_REFERENCE_RE.fullmatch(f"${{ssm:{name}}}")
    ]
    if unsupported:
        raise HarnessError(
            f"Unsupported SSM references in serverless.yml: {unsupported}. "
            "The harness only pre-resolves plain ${ssm:/path} references."
        )
    names = list(dict.fromkeys(SSM_REFERENCE_RE.findall(text)))
    if not names:
        ensure_ssm_env()
        return
    log(
        f"Pre-resolving {len(names)} SSM parameters from Floci "
        "for the Serverless copy (values stay out of the log)"
    )
    env, metadata = fetch_ssm_env(names)
    metadata_by_name = {item["name"]: item for item in metadata}
    for name in names:
        item = metadata_by_name[name]
        if item["type"] == "StringList":
            replacement = "[" + ", ".join(
                f'"${{env:{ssm_env_name(name, index)}}}"'
                for index in range(item["count"])
            ) + "]"
        else:
            replacement = f"${{env:{ssm_env_name(name)}}}"
        text = text.replace(f"${{ssm:{name}}}", replacement)
    # The template comment mentions ${ssm:...} literally; reword it in
    # the copy so the strict guard below can reject any SSM syntax.
    text = text.replace("${ssm:...}", "SSM")
    if SSM_ANY_REFERENCE_RE.search(text):
        raise HarnessError("SSM reference remained in disposable serverless.yml.")
    path.write_text(text, encoding="utf-8")
    WORK.mkdir(parents=True, exist_ok=True)
    SSM_METADATA_FILE.write_text(
        json.dumps(metadata, indent=2), encoding="utf-8"
    )
    RESOLVED_SSM_ENV.clear()
    RESOLVED_SSM_ENV.update(env)
    log("  disposable serverless.yml now contains no SSM variable references")


def ensure_ssm_env() -> None:
    """Make pre-resolved SSM values available for an sls command.

    In the same process they are already in memory. In a separate
    --teardown process they are fetched again from Floci using the
    value-free metadata saved at deploy time. A copy that still has
    ${ssm:...} references (for example from an interrupted older run)
    is resolved here, before Serverless can see it.
    """
    if RESOLVED_SSM_ENV:
        return
    path = APP_COPY / "serverless.yml"
    if not path.exists():
        raise HarnessError(
            "Disposable serverless.yml copy is missing; cannot run Serverless."
        )
    if SSM_REFERENCE_RE.search(path.read_text(encoding="utf-8")):
        resolve_ssm_references()
        return
    if not SSM_METADATA_FILE.exists():
        raise HarnessError(
            "SSM resolution metadata is missing; refusing to run Serverless "
            "without the pre-resolved emulator values."
        )
    metadata = json.loads(SSM_METADATA_FILE.read_text(encoding="utf-8"))
    names = [item["name"] for item in metadata]
    log(f"Re-reading {len(names)} SSM parameters from Floci for teardown")
    env, _ = fetch_ssm_env(names, expected=metadata)
    RESOLVED_SSM_ENV.update(env)


def assert_serverless_copy_safe() -> None:
    """Refuse Serverless unless the loopback redirect is fully armed."""
    path = APP_COPY / "serverless.yml"
    if not path.exists():
        raise HarnessError("Disposable serverless.yml copy is missing.")
    text = path.read_text(encoding="utf-8")
    required = (
        "  localstack:\n"
        "    stages: [staging, production]\n"
        "    host: http://127.0.0.1\n"
        "    edgePort: 4566\n"
        "    autostart: false\n",
        "      AWS_ENDPOINT_URL_S3: http://floci:4566\n",
        "plugins:\n"
        "  - serverless-localstack # local Floci harness only; first on purpose\n",
    )
    if any(snippet not in text for snippet in required):
        raise HarnessError(
            "Disposable serverless.yml lost its loopback redirect plugin "
            "configuration; refusing to run Serverless."
        )
    plugin_index = text.index("- serverless-localstack")
    for other_plugin in ("- serverless-prune-plugin", "- serverless-plugin-aws-alerts"):
        if other_plugin in text and text.index(other_plugin) < plugin_index:
            raise HarnessError(
                "serverless-localstack must stay first in the disposable "
                "copy plugin list; refusing to run Serverless."
            )
    if re.search(r"(?m)^\s+endpoint\s*:", text):
        raise HarnessError(
            "Disposable serverless.yml contains an endpoint property. "
            "Serverless Framework v3 does not support provider.endpoint; "
            "refusing to run Serverless."
        )
    if SSM_ANY_REFERENCE_RE.search(text):
        raise HarnessError(
            "Refusing to run Serverless: ${ssm:...} references remain in "
            "the disposable copy and would bypass the emulator endpoint."
        )
    if not re.search(r"(?m)^      DB_PORT: '[0-9]+'$", text):
        raise HarnessError(
            "Disposable serverless.yml lost the Floci RDS proxy DB_PORT; "
            "refusing to deploy production against port 5432."
        )
    plugin_package = (
        APP_COPY / "node_modules" / "serverless-localstack" / "package.json"
    )
    if not plugin_package.exists():
        raise HarnessError(
            "serverless-localstack is not installed in the disposable "
            "copy; refusing to run Serverless against real AWS endpoints."
        )
    try:
        installed_version = json.loads(
            plugin_package.read_text(encoding="utf-8")
        ).get("version")
    except (OSError, json.JSONDecodeError) as error:
        raise HarnessError(
            "Could not verify the disposable serverless-localstack install."
        ) from error
    if installed_version != SERVERLESS_LOCALSTACK_VERSION:
        raise HarnessError(
            "Disposable serverless-localstack version is "
            f"{installed_version!r}, expected {SERVERLESS_LOCALSTACK_VERSION}; "
            "refusing to run Serverless."
        )


def install_serverless_localstack() -> None:
    """Install the redirect plugin only inside the disposable copy."""
    package_files = [APP_COPY / "package.json", APP_COPY / "package-lock.json"]
    before = {path.name: path.read_bytes() for path in package_files}
    log(
        "Installing serverless-localstack "
        f"{SERVERLESS_LOCALSTACK_VERSION} in the disposable copy only"
    )
    run(
        [
            "npm", "install", "--no-save", "--ignore-scripts",
            "--no-audit", "--no-fund",
            f"serverless-localstack@{SERVERLESS_LOCALSTACK_VERSION}",
        ],
        cwd=APP_COPY,
    )
    if any(path.read_bytes() != before[path.name] for path in package_files):
        raise HarnessError(
            "Disposable package.json/package-lock.json changed while "
            "installing the harness-only plugin; aborting."
        )
    assert_serverless_copy_safe()
    log("  Serverless AWS clients will be redirected to Floci loopback")

PROVIDER_OVERRIDE = """\
# Generated by local/harness.py inside a disposable copy. Never commit
# this file into infra/: it points Terraform at the Floci emulator
# with fake credentials and disables every real-AWS validation call.
provider "aws" {
  access_key                  = "test"
  secret_key                  = "test"
  skip_credentials_validation = true
  skip_metadata_api_check     = true
  skip_requesting_account_id  = true
  s3_use_path_style           = true

  endpoints {
    cloudfront = "http://127.0.0.1:4566"
    ec2        = "http://127.0.0.1:4566"
    efs        = "http://127.0.0.1:4566"
    iam        = "http://127.0.0.1:4566"
    rds        = "http://127.0.0.1:4566"
    s3         = "http://127.0.0.1:4566"
    ssm        = "http://127.0.0.1:4566"
    sts        = "http://127.0.0.1:4566"
  }
}
"""


def prepare_terraform_copy(stage: str) -> Path:
    source = APP_COPY / "infra" / stage
    target = WORK / "terraform" / stage
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(source, target, ignore=IGNORE)
    # Local state only: the real S3 backend must never be touched.
    backend = target / "backend.tf"
    if backend.exists():
        backend.unlink()
    # Floci does not seed the default RDS parameter groups, so a
    # parameter_group_name would fail the apply. The template does
    # not set one; strip it here, in the disposable copy only, so a
    # future template change does not silently break the harness.
    for tf_file in target.glob("*.tf"):
        lines = tf_file.read_text(encoding="utf-8").splitlines(keepends=True)
        kept = [
            line
            for line in lines
            if not re.match(r"\s*parameter_group_name\s*=", line)
        ]
        if len(kept) != len(lines):
            log(f"  stripped parameter_group_name from local copy of {tf_file.name}")
            tf_file.write_text("".join(kept), encoding="utf-8")
    (target / "floci_override.tf").write_text(PROVIDER_OVERRIDE, encoding="utf-8")
    return target


def terraform(stage: str, *args: str) -> None:
    plugin_cache = WORK / "tf-plugin-cache"
    plugin_cache.mkdir(parents=True, exist_ok=True)
    run(
        ["terraform", f"-chdir={WORK / 'terraform' / stage}", *args],
        extra_env={"TF_PLUGIN_CACHE_DIR": str(plugin_cache)},
    )


def _yaml_scalar(value: str) -> str:
    """Return a plain/quoted YAML scalar without its inline comment."""
    value = value.strip()
    if value[:1] in {"'", '"'}:
        quote = value[0]
        end = value.find(quote, 1)
        if end == -1:
            raise HarnessError(f"Unterminated quoted YAML scalar: {value!r}")
        return value[1:end]
    return value.split(" #", 1)[0].strip()


def function_name(stage: str, serverless_file: Path | None = None) -> str:
    """Derive the deployed Lambda name from serverless.yml.

    Serverless Framework names a function
    ``<service>-<stage>-<function key>`` unless the function declares
    an explicit ``name:``. Reading both values from the real
    configuration keeps the harness correct if a template user
    renames the service or the function key; hard-coding the suffix
    is what made an earlier run look up ``...-django`` after a
    successful deploy of ``...-app``. Only the small, stable subset
    of YAML needed here is parsed, so the harness stays stdlib-only.
    """
    if stage not in STAGES:
        raise HarnessError(f"Unknown stage for function name: {stage!r}")
    path = serverless_file or SERVERLESS_FILE
    lines = path.read_text(encoding="utf-8").splitlines()

    service = ""
    functions: dict[str, str] = {}
    section = ""
    current_function = ""
    function_entry_indent: int | None = None
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        top_level = re.match(r"^([A-Za-z][\w-]*):(?:\s+(.*))?$", line)
        if top_level:
            section = top_level.group(1)
            current_function = ""
            function_entry_indent = None
            if section == "service":
                service = _yaml_scalar(top_level.group(2) or "")
            continue
        if section != "functions":
            continue
        # Both mapping form ("  app:") and the list form this
        # template uses ("  - app:") declare a function key.
        entry = re.match(r"^(\s+)(?:-\s+)?([A-Za-z][\w-]*):\s*$", line)
        if entry and (
            function_entry_indent is None
            or len(entry.group(1)) == function_entry_indent
        ):
            function_entry_indent = len(entry.group(1))
            current_function = entry.group(2)
            functions.setdefault(current_function, "")
            continue
        explicit = re.match(r"^\s+name:\s+(.+)$", line)
        if explicit and current_function:
            functions[current_function] = _yaml_scalar(explicit.group(1))

    if not service or "${" in service:
        raise HarnessError(
            f"Could not read a plain service name from {path.name}; "
            "the harness cannot derive the Lambda function name."
        )
    if "app" in functions:
        function_key = "app"
    elif len(functions) == 1:
        function_key = next(iter(functions))
    else:
        raise HarnessError(
            f"Expected an 'app' function in {path.name}, found: "
            f"{sorted(functions) or 'none'}"
        )

    explicit_name = functions[function_key]
    if explicit_name:
        name = (
            explicit_name.replace("${self:service}", service)
            .replace("${sls:stage}", stage)
            .replace("${opt:stage}", stage)
            .replace("${self:provider.stage}", stage)
        )
        if "${" in name:
            raise HarnessError(
                f"Unsupported variable in explicit function name: {explicit_name!r}"
            )
    else:
        name = f"{service}-{stage}-{function_key}"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name):
        raise HarnessError(f"Derived Lambda function name is invalid: {name!r}")
    return name


def serverless_env() -> dict[str, str]:
    # Deliberately no DJANGO_ALLOWED_HOST: the regional wildcard in
    # the settings must cover the emulated Function URL host on the
    # first and only deploy, mirroring the real first deploy.
    extra_env = dict(RESOLVED_SSM_ENV)
    extra_env["DJANGO_SUPERUSER_EMAIL"] = "local-harness@example.invalid"
    return extra_env


def verify_serverless_redirect(stage: str) -> None:
    """Prove the plugin armed before deploy/remove/package can call AWS.

    `sls print` loads the configuration and plugins without deploying.
    Its output contains the pre-resolved emulator secrets, so it is
    captured sensitively and never copied to the harness log.
    """
    result = run(
        ["npx", "sls", "print", "--stage", stage],
        cwd=APP_COPY,
        extra_env=serverless_env(),
        capture=True,
        sensitive=True,
        check=False,
    )
    output = result.stdout or ""
    if (
        result.returncode != 0
        or "serverless-localstack: Reconfigured endpoints" not in output
        or "unrecognized property 'endpoint'" in output
        or "Skipping serverless-localstack" in output
    ):
        raise HarnessError(
            "Serverless loopback redirect preflight failed for "
            f"{stage}; refusing to run the requested Serverless command."
        )
    log(f"  Serverless redirect preflight ok for {stage} (Floci loopback)")


def sls(
    stage: str,
    *args: str,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    ensure_ssm_env()
    assert_serverless_copy_safe()
    verify_serverless_redirect(stage)
    return run(
        ["npx", "sls", *args, "--stage", stage],
        cwd=APP_COPY,
        extra_env=serverless_env(),
        check=check,
    )

def function_url(stage: str) -> str:
    data = aws_json(
        "lambda", "get-function-url-config",
        "--function-name", function_name(stage), "--output", "json",
    )
    url = data.get("FunctionUrl", "")
    if not url:
        raise HarnessError(f"No Function URL returned for {stage}: {data}")
    return url


def invoke_command(stage: str, command: str) -> dict:
    payload = WORK / f"invoke-{stage}-{command}.json"
    response = WORK / f"response-{stage}-{command}.json"
    payload.write_text(
        json.dumps({"management_command": command}), encoding="utf-8"
    )
    log(f"Invoking management command '{command}' on {stage}")
    result = run(
        [
            "aws", "--endpoint-url", ENDPOINT, "--region", REGION,
            "lambda", "invoke",
            "--function-name", function_name(stage),
            "--payload", f"file://{payload.as_posix()}",
            "--cli-binary-format", "raw-in-base64-out",
            str(response),
        ],
        capture=True,
    )
    meta = json.loads(result.stdout or "{}")
    body = json.loads(response.read_text(encoding="utf-8") or "{}")
    if meta.get("FunctionError") or body.get("statusCode") != 200:
        raise HarnessError(
            f"Management command '{command}' failed on {stage}: "
            f"meta={meta} body={body}"
        )
    log(f"  {command} ok: {body.get('body', '')[:200]}")
    return body


def ssm_value(name: str) -> str:
    return str(ssm_parameter(name)["Value"])


class FunctionUrlClient:
    """Minimal browser-like HTTP client for the emulated Function URL.

    Connects to 127.0.0.1:4566 directly and sends the Function URL
    host in the Host header, so no wildcard DNS for the emulated
    hostname is required on the host machine. X-Forwarded-Proto
    simulates the HTTPS termination a real Function URL provides,
    which Django's secure-cookie and CSRF settings expect.

    Redirects are followed like a browser (up to five hops), because
    Django, serverless-wsgi, or the emulator may normalize a path or
    scheme with a 301/302 before the real page answers. Absolute
    redirect targets for the emulated host are mapped back to the
    loopback connection; redirects to any other host are refused so
    the harness can never be led off the emulator.
    """

    REDIRECT_STATUSES = {301, 302, 303, 307, 308}
    MAX_REDIRECTS = 5

    def __init__(self, base_url: str) -> None:
        parsed = urllib.parse.urlparse(base_url)
        self.host = parsed.hostname or ""
        self.port = parsed.port or 4566
        self.cookies: dict[str, str] = {}
        self.final_path = "/"
        self.last_location = ""

    @staticmethod
    def _scrub_location(location: str) -> str:
        """Location for logs: keep shape, drop query values/fragments."""
        parsed = urllib.parse.urlparse(location)
        query = "&".join(
            f"{key}=[redacted]"
            for key, _value in urllib.parse.parse_qsl(
                parsed.query, keep_blank_values=True
            )
        )
        return safe_text(
            urllib.parse.urlunparse(
                (parsed.scheme, parsed.netloc, parsed.path, "", query, "")
            )
        )

    def _resolve_redirect(self, current_path: str, location: str) -> str:
        base = f"https://{self.host}:{self.port}{current_path}"
        resolved = urllib.parse.urljoin(base, location)
        parsed = urllib.parse.urlparse(resolved)
        if parsed.scheme not in {"http", "https"}:
            raise HarnessError(
                "Refusing Function URL redirect with unsupported scheme: "
                f"{self._scrub_location(location)}"
            )
        if (parsed.hostname or "") != self.host:
            raise HarnessError(
                "Refusing Function URL redirect to a different host: "
                f"{self._scrub_location(location)}"
            )
        if parsed.port not in (None, 80, 443, self.port):
            raise HarnessError(
                "Refusing Function URL redirect to an unexpected port: "
                f"{self._scrub_location(location)}"
            )
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        return path

    def _request_once(
        self,
        method: str,
        path: str,
        body: bytes | None,
        content_type: str | None,
        referer_path: str,
    ) -> tuple[int, dict[str, str], str]:
        headers = {
            "Host": f"{self.host}:{self.port}",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": self.host,
            "Origin": f"https://{self.host}",
            "Referer": f"https://{self.host}{referer_path}",
        }
        if self.cookies:
            headers["Cookie"] = "; ".join(
                f"{name}={value}" for name, value in self.cookies.items()
            )
        if content_type:
            headers["Content-Type"] = content_type
        connection = http.client.HTTPConnection("127.0.0.1", 4566, timeout=120)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            text = response.read().decode("utf-8", errors="replace")
            response_headers = {k.lower(): v for k, v in response.getheaders()}
            for header in response.msg.get_all("Set-Cookie") or []:
                # Some emulator/proxy paths combine several cookies
                # into one Set-Cookie header. Parse every name=value
                # pair at a cookie boundary, skipping attributes such
                # as Path=/ and the comma inside an expires date.
                for name, value in re.findall(
                    r"(?:^|,\s*)([A-Za-z0-9_-]+)=([^;,]*)", header
                ):
                    if name.lower() not in {
                        "domain", "expires", "max-age", "path", "samesite",
                    }:
                        self.cookies[name.strip()] = value.strip()
            return response.status, response_headers, text
        finally:
            connection.close()

    def request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        content_type: str | None = None,
    ) -> tuple[int, dict[str, str], str]:
        current_method = method.upper()
        current_path = path
        current_body = body
        current_content_type = content_type
        referer_path = path
        visited: set[tuple[str, str]] = set()
        self.last_location = ""
        for hop in range(self.MAX_REDIRECTS + 1):
            key = (current_method, current_path)
            if key in visited:
                raise HarnessError(
                    "Function URL redirect loop detected at "
                    f"{current_method} {self._scrub_location(current_path)}"
                )
            visited.add(key)
            status, headers, text = self._request_once(
                current_method,
                current_path,
                current_body,
                current_content_type,
                referer_path,
            )
            self.final_path = current_path
            location = headers.get("location", "")
            if status not in self.REDIRECT_STATUSES or not location:
                return status, headers, text
            self.last_location = self._scrub_location(location)
            if hop >= self.MAX_REDIRECTS:
                raise HarnessError(
                    f"Too many Function URL redirects (>{self.MAX_REDIRECTS}); "
                    f"last Location: {self.last_location}"
                )
            log(
                f"  redirect {hop + 1}: {current_method} "
                f"{self._scrub_location(current_path)} -> HTTP {status} "
                f"Location: {self.last_location}"
            )
            next_path = self._resolve_redirect(current_path, location)
            if status in {301, 302, 303} and current_method not in {
                "GET",
                "HEAD",
            }:
                # Browser behavior: the follow-up becomes a GET and
                # the original body/content type are dropped.
                current_method = "GET"
                current_body = None
                current_content_type = None
            referer_path = current_path
            current_path = next_path
        raise HarnessError("Function URL redirect handling did not finish")


def csrf_token(html: str, context: str = "Admin page") -> str:
    """Extract the CSRF token regardless of input attribute order."""

    for tag in re.findall(r"<input\b[^>]*>", html, flags=re.IGNORECASE):
        attributes = {
            name.lower(): html_lib.unescape(value)
            for name, _quote, value in re.findall(
                r"([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*([\"'])(.*?)\2",
                tag,
                flags=re.DOTALL,
            )
        }
        if attributes.get("name") == "csrfmiddlewaretoken":
            token = attributes.get("value", "")
            if token:
                return token
    raise HarnessError(
        f"CSRF token not found in {context}: {safe_text(html, 500)}"
    )



def admin_error_text(body: str, limit: int = 500) -> str:
    """Diagnosable snippet from an Admin response body.

    A rejected Admin form re-renders the whole page; the first 500
    characters are <head> boilerplate and hide the actual error.
    Extract the errornote/errorlist text (scrubbed) when present,
    and fall back to a plain body snippet otherwise.
    """
    messages: list[str] = []
    for block in re.findall(
        r'<(?:p|ul|div)\b[^>]*class="[^"]*\berror(?:note|list)\b[^"]*"[^>]*>'
        r"(.*?)</(?:p|ul|div)>",
        body,
        flags=re.IGNORECASE | re.DOTALL,
    ):
        items = re.findall(r"<li\b[^>]*>(.*?)</li>", block, flags=re.I|re.S)
        for item in items or [block]:
            text = html_lib.unescape(re.sub(r"<[^>]+>", " ", item))
            text = " ".join(text.split())
            if text and text not in messages:
                messages.append(text)
    if messages:
        return safe_text("Admin errors: " + " | ".join(messages), limit)
    return safe_text(body, limit)


def check_stage(stage: str, url: str) -> None:
    log(f"Checking {stage} Function URL: {url}")
    client = FunctionUrlClient(url)

    log(f"  {stage} hello view GET /")
    status, _, body = client.request("GET", "/")
    log(f"  {stage} hello view HTTP {status}")
    if status != 200 or "Hello" not in body:
        raise HarnessError(
            f"{stage} hello view failed: HTTP {status}: "
            f"{admin_error_text(body)}"
        )
    log(f"  hello view ok (HTTP {status})")

    log(f"  {stage} Admin login page GET /admin/login/?next=/admin/")
    status, _, body = client.request("GET", "/admin/login/?next=/admin/")
    log(
        f"  {stage} Admin login page HTTP {status}; "
        f"cookies present: {sorted(client.cookies)}"
    )
    if status != 200 or "csrfmiddlewaretoken" not in body:
        raise HarnessError(
            f"{stage} Admin login page failed: HTTP {status} "
            f"final_path={client.final_path} "
            f"location={client.last_location or '-'}: "
            f"{admin_error_text(body)}"
        )
    log(
        f"  reading {stage} superuser username/password from "
        "emulated SSM (values not logged)"
    )
    username = ssm_value(f"/{stage}/django/superuser-username")
    password = ssm_value(f"/{stage}/django/superuser-password")
    form = urllib.parse.urlencode(
        {
            "csrfmiddlewaretoken": csrf_token(
                body, f"{stage} Admin login page"
            ),
            "username": username,
            "password": password,
            "next": "/admin/",
        }
    ).encode()
    log(f"  {stage} Admin login POST /admin/login/?next=/admin/")
    status, headers, body = client.request(
        "POST", "/admin/login/?next=/admin/", form,
        "application/x-www-form-urlencoded",
    )
    log(
        f"  {stage} Admin login POST HTTP {status} "
        f"final_path={client.final_path}; "
        f"cookies present: {sorted(client.cookies)}"
    )
    # Redirects are followed, so success lands on the Admin index.
    # A failed login also returns 200, but stays on the login form
    # with an error note and no session cookie: never accept that.
    if (
        status != 200
        or not client.final_path.startswith("/admin/")
        or client.final_path.startswith("/admin/login")
        or "sessionid" not in client.cookies
        or "errornote" in body
        or "Please enter the correct" in body
    ):
        raise HarnessError(
            f"{stage} Admin login failed: HTTP {status} "
            f"final_path={client.final_path} "
            f"location={client.last_location or '-'}: "
            f"{admin_error_text(body)}"
        )
    log("  Admin login ok")

    log(f"  {stage} Admin add page GET /admin/app/category/add/")
    status, _, body = client.request("GET", "/admin/app/category/add/")
    log(
        f"  {stage} Admin add page HTTP {status}; "
        f"cookies present: {sorted(client.cookies)}"
    )
    if status != 200 or "csrfmiddlewaretoken" not in body:
        raise HarnessError(
            f"{stage} Admin add page failed: HTTP {status} "
            f"final_path={client.final_path} "
            f"location={client.last_location or '-'}: "
            f"{admin_error_text(body)}"
        )
    boundary = "----floci-harness-boundary"
    parts = [
        f"--{boundary}\r\nContent-Disposition: form-data; "
        f'name="csrfmiddlewaretoken"\r\n\r\n'
        f'{csrf_token(body, f"{stage} Admin add page")}\r\n',
        f"--{boundary}\r\nContent-Disposition: form-data; "
        f'name="name"\r\n\r\nLocal harness {stage}\r\n',
        f"--{boundary}\r\nContent-Disposition: form-data; "
        f'name="description"\r\n\r\nUploaded by the Floci harness\r\n',
        f"--{boundary}\r\nContent-Disposition: form-data; "
        f'name="image"; filename="harness-{stage}.png"\r\n'
        "Content-Type: image/png\r\n\r\n",
    ]
    payload = encode_multipart_file_parts(
        "".join(parts).encode() + PNG_1X1
        + f"\r\n--{boundary}--\r\n".encode(),
        boundary,
    )
    log(f"  {stage} Admin image upload POST /admin/app/category/add/")
    status, headers, body = client.request(
        "POST", "/admin/app/category/add/", payload,
        f"multipart/form-data; boundary={boundary}",
    )
    log(
        f"  {stage} Admin image upload POST HTTP {status} "
        f"final_path={client.final_path}"
    )
    # Success redirects to the changelist (followed to a final 200);
    # a rejected upload re-renders the add form with errors. The S3
    # listing below remains the decisive proof either way.
    if (
        status != 200
        or client.final_path.startswith("/admin/app/category/add")
        or "errornote" in body
        or "errorlist" in body
    ):
        raise HarnessError(
            f"{stage} Admin image upload failed: HTTP {status} "
            f"final_path={client.final_path} "
            f"location={client.last_location or '-'}: "
            f"{admin_error_text(body)}"
        )
    log("  Admin image upload accepted")

    bucket_parameter = STAGE_BUCKET_PARAMETERS[stage]
    log(f"  reading {stage} upload bucket from emulated SSM")
    bucket = ssm_value(bucket_parameter)
    listing = aws_json(
        "s3api", "list-objects-v2", "--bucket", bucket,
        "--prefix", "media/categories/", "--output", "json",
    )
    keys = [item["Key"] for item in listing.get("Contents", [])]
    if not any(key.endswith(".png") for key in keys):
        raise HarnessError(
            f"{stage} upload not found in emulated S3 bucket {bucket}: {keys}"
        )
    log(f"  upload verified in emulated S3: {keys}")




def _ssm_value_quiet(name: str) -> str:
    """Read emulated SSM without logging command or value.

    Used by --admin-password, whose output is for the terminal
    only: run()/log() would write command lines to harness.log.
    """
    executable = shutil.which("aws") or "aws"
    result = subprocess.run(
        [
            executable, "--endpoint-url", ENDPOINT, "--region", REGION,
            "ssm", "get-parameter", "--name", name,
            "--with-decryption", "--output", "json",
        ],
        env=child_env(), text=True, capture_output=True, timeout=30,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise HarnessError(detail.splitlines()[-1] if detail else
                           "AWS CLI failed")
    parameter = json.loads(result.stdout or "{}").get("Parameter") or {}
    if parameter.get("Name") != name or "Value" not in parameter:
        raise HarnessError(f"Unexpected SSM response for parameter {name}.")
    return str(parameter["Value"])


def print_admin_password(stage: str) -> None:
    """Print one stage's Admin credentials from emulated SSM.

    Emulator only: loopback endpoint, fake credentials, and the
    password goes to stdout (and the Windows clipboard) but never
    to harness.log. Does not start or clean any environment.
    """
    if not shutil.which("aws"):
        raise HarnessError(
            "AWS CLI not found on PATH; it is required to read the "
            "emulated SSM parameters."
        )
    try:
        username = _ssm_value_quiet(
            f"/{stage}/django/superuser-username"
        )
        password = _ssm_value_quiet(
            f"/{stage}/django/superuser-password"
        )
    except Exception as error:
        raise HarnessError(
            f"Could not read {stage} Admin credentials from Floci "
            f"at {ENDPOINT}. Is a harness run kept up? Start one "
            "with .\\local\\run.ps1 (macOS/Linux: ./local/run.sh), "
            "then retry. "
            f"({type(error).__name__}: {safe_text(error)})"
        ) from error
    print(f"{stage} Admin (emulator only):")
    print(f"  Browser: http://127.0.0.1:{BROWSER_PORTS[stage]}/admin/")
    print(f"  Username: {username}")
    print(f"  Password: {password}")
    if os.name == "nt":
        try:
            subprocess.run(
                ["clip"], input=password, text=True, check=True,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            print("  (password copied to the clipboard)")
        except Exception:
            pass


def print_access_summary(urls: dict[str, str]) -> None:
    """Print manual-test access details without printing any secret."""
    if not urls:
        return
    log("Manual access (emulator only, fake test/test credentials):")
    for stage in STAGES:
        url = urls.get(stage)
        if not url:
            continue
        host = urllib.parse.urlparse(url).hostname or ""
        try:
            username = ssm_value(f"/{stage}/django/superuser-username")
        except Exception as error:
            log(
                f"  WARNING: could not read {stage} Admin username "
                f"from emulated SSM: {type(error).__name__}: "
                f"{safe_text(error)}"
            )
            username = "site-owner (check SSM if changed)"
        log(f"  {stage} hello: {url}")
        log(f"  {stage} Admin: {url.rstrip('/')}/admin/")
        proxy = BROWSER_PROXIES.get(stage)
        if proxy:
            log(f"  {stage} browser hello: {proxy}/")
            log(f"  {stage} browser Admin: {proxy}/admin/")
        try:
            log(f"  {stage} Lambda function: {function_name(stage)}")
        except Exception as error:
            log(
                f"  WARNING: could not derive {stage} Lambda function "
                f"name for the access summary: {type(error).__name__}: "
                f"{safe_text(error)}"
            )
        log(f"  {stage} Admin username: {username}")
        log(
            f"  {stage} Admin password: "
            f".\\local\\run.ps1 -AdminPassword {stage} "
            f"(macOS/Linux: ./local/run.sh --admin-password {stage})"
        )
        log(
            f"  {stage} curl hello: curl.exe -i "
            f'-H "Host: {host}:4566" -H "X-Forwarded-Proto: https" '
            "http://127.0.0.1:4566/"
        )
    log("  Browser note: open the 127.0.0.1 browser URLs above; the")
    log("  emulated Function URL hostname itself may not resolve or")
    log("  terminate TLS locally. curl/PowerShell examples are in")
    log("  local/README.md.")
    log("  Clean up when done: .\\local\\run.ps1 -Teardown (fast)")
    log("  (macOS/Linux: ./local/run.sh --teardown; a plain re-run")
    log("  also fast-cleans the previous environment first)")


def _floci_sidecar_names() -> list[str]:
    """Names of Floci-managed sidecar containers, wherever attached.

    Floci starts Lambda/RDS/ECR containers through the Docker socket;
    an interrupted teardown can leave them behind (the ECR registry
    sidecar survived one), attached to the harness network or not.
    Only names identifying them as Floci-managed are returned.
    """
    result = run(
        ["docker", "ps", "-a", "--format", "{{.Names}}"],
        capture=True,
        check=False,
    )
    if result.returncode != 0:
        return []
    return [
        name for name in (result.stdout or "").split()
        if name.startswith(("floci-", "floci_"))
        or name.startswith("django-lambda-floci-")
    ]


def _network_attached_names() -> list[str] | None:
    """Containers attached to the harness network, None if absent."""
    inspect = run(
        [
            "docker", "network", "inspect", HARNESS_NETWORK,
            "--format", "{{range .Containers}}{{.Name}} {{end}}",
        ],
        capture=True,
        check=False,
    )
    if inspect.returncode != 0:
        return None
    return (inspect.stdout or "").split()


def _is_floci_volume_name(name: str) -> bool:
    """True for volumes the harness may delete automatically.

    Named volumes identifying as Floci/harness-managed, plus
    anonymous volumes (64-hex names) that were attached to a Floci
    sidecar. Anything else is unknown and never deleted.
    """
    return (
        name.startswith(("floci-", "floci_", "django-lambda-floci"))
        or re.fullmatch(r"[0-9a-f]{64}", name) is not None
    )


def _floci_volume_names() -> list[str]:
    """Leftover Floci-managed named volumes, wherever they are.

    The ECR registry sidecar stores repositories in a volume that
    survives container removal; without deleting it, a re-run
    finds the previous run's ECR repository already present.
    Only clearly Floci/harness-named volumes are returned.
    """
    result = run(
        ["docker", "volume", "ls", "--format", "{{.Name}}"],
        capture=True,
        check=False,
    )
    if result.returncode != 0:
        return []
    return [
        name for name in (result.stdout or "").split()
        if name.startswith(("floci-", "floci_", "django-lambda-floci"))
    ]


def _sidecar_volume_names(sidecars: list[str]) -> list[str]:
    """Removable volumes attached to the given sidecar containers."""
    if not sidecars:
        return []
    result = run(
        [
            "docker", "inspect",
            "--format",
            "{{range .Mounts}}{{if eq .Type \"volume\"}}"
            "{{.Name}} {{end}}{{end}}",
            *sidecars,
        ],
        capture=True,
        check=False,
    )
    if result.returncode != 0:
        return []
    return [
        name for name in (result.stdout or "").split()
        if _is_floci_volume_name(name)
    ]


def _remove_floci_volumes(names: list[str]) -> None:
    removable = sorted(set(names))
    if not removable:
        return
    log("Removing Floci sidecar volumes: " + ", ".join(removable))
    run(["docker", "volume", "rm", "-f", *removable], check=False)


def cleanup_compose_network() -> list[str]:
    """Remove the harness Compose project, network, and sidecars.

    Compose down can report "Resource is still in use" while still
    exiting successfully when Floci sidecars stay attached to the
    network. Only containers whose names identify them as
    Floci-managed are removed automatically; anything else attached
    to the harness network is reported, never deleted.
    """
    failures: list[str] = []
    for attempt in range(3):
        compose(
            "--profile", "browser", "down", "-v", "--remove-orphans",
            check=False,
        )
        attached = _network_attached_names()
        sidecars = _floci_sidecar_names()
        if attached is None and not sidecars:
            _remove_floci_volumes(_floci_volume_names())
            return failures
        unknown = [
            name for name in (attached or [])
            if name not in sidecars
        ]
        if unknown:
            failures.append(
                "Compose network still has non-Floci containers "
                f"attached ({', '.join(unknown)}); remove them "
                f"manually, then run: docker network rm {HARNESS_NETWORK}"
            )
            return failures
        if sidecars:
            log(
                "Removing Floci sidecar containers: "
                + ", ".join(sidecars)
            )
            volumes = _sidecar_volume_names(sidecars)
            # -v drops anonymous volumes with the containers; named
            # Floci volumes are removed explicitly right after.
            run(["docker", "rm", "-fv", *sidecars], check=False)
            _remove_floci_volumes(volumes)
        if attached is not None:
            run(
                ["docker", "network", "rm", HARNESS_NETWORK],
                capture=True,
                check=False,
            )
        if attempt < 2:
            time.sleep(2)
    _remove_floci_volumes(_floci_volume_names())
    if _network_attached_names() is not None or _floci_sidecar_names():
        failures.append(
            f"docker compose down left network {HARNESS_NETWORK} or "
            "Floci sidecars behind; inspect with: "
            f"docker network inspect {HARNESS_NETWORK}"
        )
    return failures


def wipe_work_dir() -> None:
    """Delete local/.work (state, copies, emulator secrets), keep log.

    The log is the artifact users send when reporting a run, so it
    survives; everything else under .work can contain emulator
    secrets and is only needed while an environment is up.
    """
    resolved = WORK.resolve()
    if resolved.parent != LOCAL_DIR.resolve() or resolved.name != ".work":
        raise HarnessError(
            f"Refusing to wipe unexpected work directory: {resolved}"
        )
    log_bytes = LOG_FILE.read_bytes() if LOG_FILE.exists() else b""
    shutil.rmtree(resolved, ignore_errors=True)
    WORK.mkdir(parents=True, exist_ok=True)
    if log_bytes:
        LOG_FILE.write_bytes(log_bytes)
    RESOLVED_SSM_ENV.clear()
    BROWSER_PROXIES.clear()


def fast_cleanup() -> None:
    """Fast cleanup of a previous disposable environment.

    Compose down with volumes, Floci sidecars, harness network, and
    local/.work. No Serverless remove and no Terraform destroy: the
    emulator state is disposable, and the full destroy path hung
    twice inside Floci (a data-source read and a subnet destroy,
    each around ten minutes). Use --full-teardown to prove that
    path deliberately.
    """
    log("Fast cleanup (Compose down, Floci sidecars, local/.work; "
        "no Serverless remove, no Terraform destroy)")
    failures = cleanup_compose_network()
    wipe_work_dir()
    if failures:
        raise HarnessError("Fast cleanup incomplete: " + "; ".join(failures))
    log("Fast cleanup complete. Log kept at local/.work/harness.log")


def previous_environment_present() -> bool:
    state = load_state()
    if state.get("applied") or state.get("deployed"):
        return True
    if _network_attached_names() is not None:
        return True
    return bool(_floci_sidecar_names() or _floci_volume_names())



def empty_stage_bucket(stage: str) -> int:
    """Delete every object in a stage bucket in the emulator.

    Uploaded media (both stages) and collectstatic output
    (production) live in the Terraform-managed bucket, and S3
    refuses to delete a non-empty bucket (BucketNotEmpty), which
    made --full-teardown fail at terraform destroy. Emptying here,
    in the harness only, keeps the real template free of
    force_destroy, which would silently delete real objects on a
    real destroy. The template buckets have no versioning, so
    deleting current objects is enough. Returns the object count.
    """
    try:
        bucket = ssm_value(STAGE_BUCKET_PARAMETERS[stage])
    except HarnessError as error:
        if "ParameterNotFound" in str(error):
            log(
                f"  {stage} bucket parameter already absent; "
                "assuming a previous destroy removed it"
            )
            return 0
        raise
    log(f"  emptying {stage} bucket {bucket} before terraform destroy")
    deleted = 0
    token = None
    while True:
        args = [
            "s3api", "list-objects-v2", "--bucket", bucket,
            "--max-keys", "1000", "--output", "json",
        ]
        if token:
            args += ["--continuation-token", token]
        try:
            listing = aws_json(*args)
        except HarnessError as error:
            if "NoSuchBucket" in str(error):
                log(f"  {stage} bucket {bucket} already absent")
                return deleted
            raise
        keys = [item["Key"] for item in listing.get("Contents", [])]
        if keys:
            payload = WORK / f"delete-objects-{stage}.json"
            WORK.mkdir(parents=True, exist_ok=True)
            payload.write_text(
                json.dumps(
                    {
                        "Objects": [{"Key": key} for key in keys],
                        "Quiet": True,
                    }
                ),
                encoding="utf-8",
            )
            try:
                result = aws_json(
                    "s3api", "delete-objects", "--bucket", bucket,
                    "--delete", f"file://{payload}", "--output", "json",
                )
            finally:
                payload.unlink(missing_ok=True)
            errors = result.get("Errors", [])
            if errors:
                raise HarnessError(
                    f"Could not empty {stage} bucket {bucket}: "
                    f"{errors[:5]}"
                )
            deleted += len(keys)
        if not listing.get("IsTruncated"):
            break
        token = listing.get("NextContinuationToken")
        if not token:
            raise HarnessError(
                f"Truncated listing of {stage} bucket {bucket} "
                "without a continuation token."
            )
    log(f"  emptied {stage} bucket {bucket}: {deleted} object(s) deleted")
    return deleted


def teardown(state: dict, full: bool = False) -> None:
    if not full:
        fast_cleanup()
        return
    log("Full teardown (Serverless remove, Terraform destroy, "
        "then fast cleanup)")
    failures: list[str] = []
    deployed = list(state.get("deployed", []))
    if deployed:
        try:
            # Fetch values while emulated SSM still exists. If this
            # fails, do not invoke Serverless at all: a copy with SSM
            # references must never reach its variable resolver.
            ensure_ssm_env()
            assert_serverless_copy_safe()
        except HarnessError as error:
            failures.append(f"{type(error).__name__}: {safe_text(error)}")
            deployed = []
    for stage in reversed(deployed):
        try:
            result = sls(stage, "remove", check=False)
            if result.returncode != 0:
                output = result.stdout or ""
                missing = f"Stack with id django-lambda-{stage} does not exist"
                if missing in output:
                    log(
                        f"  {stage} Serverless stack already absent; "
                        "treating remove as done"
                    )
                else:
                    failures.append(
                        f"sls remove --stage {stage} failed "
                        f"({result.returncode})"
                    )
        except HarnessError as error:
            failures.append(f"{type(error).__name__}: {safe_text(error)}")
    for stage in reversed(state.get("applied", [])):
        try:
            empty_stage_bucket(stage)
        except HarnessError as error:
            failures.append(f"{type(error).__name__}: {safe_text(error)}")
        try:
            terraform(stage, "destroy", "-auto-approve")
        except HarnessError as error:
            failures.append(f"{type(error).__name__}: {safe_text(error)}")
    if failures:
        # Keep local/.work so the full teardown can be retried; the
        # fast cleanup below would delete the state it needs.
        raise HarnessError(
            "Full teardown incomplete: " + "; ".join(failures)
            + ". Retry --full-teardown, or use --teardown for fast "
            "cleanup of the disposable emulator state."
        )
    fast_cleanup()
    log("Full teardown complete. Log kept at local/.work/harness.log")


def run_harness(keep: bool = True) -> None:
    guard_environment()
    check_prerequisites()
    if previous_environment_present():
        log("Previous disposable harness environment found; "
            "fast-cleaning it before this run")
        fast_cleanup()
    if port_in_use():
        raise HarnessError(
            "127.0.0.1:4566 is already in use by a non-harness "
            "process. Stop it and re-run."
        )
    WORK.mkdir(parents=True, exist_ok=True)
    if LOG_FILE.exists():
        LOG_FILE.unlink()
    log(f"Starting Floci {FLOCI_IMAGE} on {ENDPOINT} (loopback only)")
    urls: dict[str, str] = {}
    state = {"applied": [], "deployed": []}
    save_state(state)
    try:
        compose("up", "-d", "floci")
        wait_for_floci()
        delete_stale_ecr_repositories()
        prepare_copies()
        for stage in STAGES:
            log(f"Terraform apply ({stage}) against Floci")
            # Record intent first so a partial apply is still torn down.
            state["applied"].append(stage)
            save_state(state)
            terraform(stage, "init")
            terraform(stage, "apply", "-auto-approve")
        configure_rds_proxy_copy()
        resolve_ssm_references()
        log("Installing Serverless Framework dependencies (npm ci)")
        run(["npm", "ci"], cwd=APP_COPY)
        install_serverless_localstack()
        for stage in STAGES:
            log(f"Deploying {stage} container function (single deploy)")
            if stage not in state["deployed"]:
                # Record intent first so a partial deploy is removed.
                state["deployed"].append(stage)
                save_state(state)
            sls(stage, "deploy")
            url = function_url(stage)
            urls[stage] = url
            host = urllib.parse.urlparse(url).hostname or ""
            if not host:
                raise HarnessError(f"Could not parse Function URL host: {url}")
            # No redeploy: the regional wildcard must already accept
            # this host. Assert the shape explicitly so an emulator
            # host change fails here with a clear reason instead of
            # surfacing later as a Django 400 in check_stage.
            wildcard_suffix = f".lambda-url.{REGION}.floci"
            if not host.endswith(wildcard_suffix):
                raise HarnessError(
                    f"{stage} Function URL host {host} does not match "
                    f"the emulated regional wildcard "
                    f"*{wildcard_suffix}; the single-deploy flow "
                    "cannot be proven against this emulator host."
                )
            log(
                f"  {stage} Function URL host {host} matches the "
                "emulated regional ALLOWED_HOSTS wildcard; "
                "no redeploy needed"
            )
            start_browser_proxy(stage, host)
            invoke_command(stage, "migrate")
            if stage == "production":
                invoke_command(stage, "collectstatic")
            invoke_command(stage, "createsuperuser")
            check_stage(stage, url)
        log("All harness checks passed for staging and production.")
    except BaseException as error:
        log(
            f"Run failed with {type(error).__name__}: {safe_text(error)}"
        )
        if keep:
            log("Leaving Floci and both environments up")
            log("for inspection (keep is the default).")
            try:
                print_access_summary(urls)
            except Exception as summary_error:
                log(
                    "WARNING: access summary failed: "
                    f"{type(summary_error).__name__}: "
                    f"{safe_text(summary_error)}"
                )
            log("Clean up later with --teardown (fast), or just "
                "re-run: a new run fast-cleans first.")
        else:
            try:
                teardown(state)
            except Exception as teardown_error:
                log(
                    "WARNING: fast cleanup after failure also failed: "
                    f"{type(teardown_error).__name__}: "
                    f"{safe_text(teardown_error)}"
                )
        raise
    if keep:
        log("Keep is the default: staging and production stay running")
        log("in Floci for manual testing.")
        print_access_summary(urls)
    else:
        teardown(state)


class HarnessArgumentParser(argparse.ArgumentParser):
    """Argument parser that also records usage errors in harness.log."""

    def error(self, message: str) -> None:
        log_failure(HarnessError(f"Invalid harness arguments: {message}"))
        super().error(message)


def main() -> int:
    parser = HarnessArgumentParser(description=__doc__)
    parser.add_argument(
        "--keep",
        dest="keep",
        action="store_true",
        default=None,
        help="leave Floci running after the run (default)",
    )
    parser.add_argument(
        "--no-keep",
        dest="keep",
        action="store_false",
        help="fast-clean everything at the end, including on failure",
    )
    parser.add_argument(
        "--teardown",
        action="store_true",
        help="fast-clean a previous kept run and exit (Compose down, "
        "Floci sidecars, local/.work; no destroy)",
    )
    parser.add_argument(
        "--admin-password",
        choices=STAGES,
        metavar="STAGE",
        help="print the stage Admin username/password from "
        "emulated SSM and exit (does not start or clean anything)",
    )
    parser.add_argument(
        "--full-teardown",
        action="store_true",
        help="Serverless remove and Terraform destroy, then fast "
        "cleanup; proves the destroy path",
    )
    args = parser.parse_args()
    if args.teardown and args.full_teardown:
        parser.error("use either --teardown or --full-teardown, not both")
    if (args.teardown or args.full_teardown) and args.keep is not None:
        parser.error("--keep/--no-keep do not combine with teardown")
    if args.admin_password and (
        args.teardown or args.full_teardown or args.keep is not None
    ):
        parser.error("--admin-password does not combine with other modes")
    try:
        guard_environment()
        if args.admin_password:
            print_admin_password(args.admin_password)
        elif args.full_teardown:
            check_prerequisites()
            teardown(load_state(), full=True)
        elif args.teardown:
            log("Checking Docker")
            check_docker()
            teardown(load_state())
        else:
            run_harness(keep=args.keep is not False)
    except SystemExit as error:
        # --help exits 0; invalid arguments were already recorded by
        # HarnessArgumentParser.error before argparse printed usage.
        return int(error.code or 0)
    except KeyboardInterrupt as error:
        log_failure(error)
        return 130
    except HarnessError as error:
        log_failure(error)
        return 1
    except Exception as error:
        log_failure(error)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
