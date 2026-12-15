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
emulated S3), and tears everything down again. See local/README.md
for what this proves and what it does not prove.
"""

from __future__ import annotations

import argparse
import base64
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
FLOCI_IMAGE = "floci/floci:2.6.0"

LOCAL_DIR = Path(__file__).resolve().parent
ROOT = LOCAL_DIR.parent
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

# 1x1 transparent PNG used for the Admin upload check.
PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8Xw8AAwMCAO+ip1sAAAAASUVORK5CYII="
)


class HarnessError(RuntimeError):
    pass


def log(message: str) -> None:
    line = f"[floci-harness] {message}"
    print(line, flush=True)
    WORK.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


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
        if not key.startswith(("AWS_", "FLOCI_SSM_"))
        and key not in {"TF_VAR_aws_profile"}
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


def check_prerequisites() -> None:
    log("Checking prerequisites")
    log("  " + tool_version(["docker", "--version"]))
    log("  " + tool_version(["docker", "compose", "version"]))
    info = run(["docker", "info"], capture=True, check=False)
    if info.returncode != 0:
        raise HarnessError(
            "Docker daemon is not reachable. Start Docker Desktop (or "
            "the Docker service) and re-run."
        )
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


def compose(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return run(
        ["docker", "compose", "-f", str(LOCAL_DIR / "compose.yaml"), *args],
        cwd=LOCAL_DIR,
        check=check,
    )


def port_in_use() -> bool:
    with socket.socket() as sock:
        sock.settimeout(1)
        return sock.connect_ex(("127.0.0.1", 4566)) == 0


def aws_json(*args: str, sensitive: bool = False) -> dict:
    result = run(
        ["aws", "--endpoint-url", ENDPOINT, "--region", REGION, *args],
        capture=True,
        sensitive=sensitive,
    )
    return json.loads(result.stdout or "{}")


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


def prepare_copies() -> None:
    log("Preparing disposable copies under local/.work")
    if APP_COPY.exists():
        shutil.rmtree(APP_COPY)
    shutil.copytree(ROOT, APP_COPY, ignore=IGNORE)
    if SSM_METADATA_FILE.exists():
        SSM_METADATA_FILE.unlink()
    RESOLVED_SSM_ENV.clear()
    patch_serverless_copy()
    for stage in STAGES:
        prepare_terraform_copy(stage)


def patch_serverless_copy() -> None:
    """Add the explicit emulator endpoint to the disposable copy.

    provider.endpoint redirects Serverless Framework's deploy calls to
    Floci, but it does not redirect the ${ssm:...} variable resolver in
    Serverless Framework v3. Those references are therefore removed
    from the copy by resolve_ssm_references() before any sls command.
    The real serverless.yml is never modified.
    """
    path = APP_COPY / "serverless.yml"
    text = path.read_text(encoding="utf-8")
    if "endpoint:" in text:
        raise HarnessError("serverless.yml already defines an endpoint; aborting.")
    marker = "  stage: ${opt:stage, 'staging'}\n"
    if marker not in text:
        raise HarnessError("Could not find provider stage line in serverless.yml.")
    text = text.replace(
        marker,
        marker + f"  endpoint: {ENDPOINT} # local Floci harness only\n",
        1,
    )
    # ALLOWED_HOSTS needs no patch: serverless.yml already reads
    # DJANGO_ALLOWED_HOST from the environment, so the harness
    # discovers the Function URL host after the first deploy and
    # redeploys with it, mirroring the documented two-step flow.
    path.write_text(text, encoding="utf-8")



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


def resolve_ssm_references() -> None:
    """Remove every ${ssm:...} reference from the disposable copy.

    Serverless Framework v3 resolves ${ssm:...} with an SSM client that
    ignores both AWS_ENDPOINT_URL and provider.endpoint, so leaving a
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
    path = APP_COPY / "serverless.yml"
    text = path.read_text(encoding="utf-8")
    if f"endpoint: {ENDPOINT}" not in text:
        raise HarnessError("Disposable serverless.yml lost its loopback endpoint.")
    if SSM_ANY_REFERENCE_RE.search(text):
        raise HarnessError(
            "Refusing to run Serverless: ${ssm:...} references remain in "
            "the disposable copy and would bypass the emulator endpoint."
        )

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


def function_name(stage: str) -> str:
    return f"django-lambda-{stage}-django"


def sls(stage: str, *args: str, allowed_host: str = "placeholder.invalid") -> None:
    ensure_ssm_env()
    assert_serverless_copy_safe()
    extra_env = dict(RESOLVED_SSM_ENV)
    extra_env.update(
        {
            "DJANGO_ALLOWED_HOST": allowed_host,
            "DJANGO_SUPERUSER_EMAIL": "local-harness@example.invalid",
        }
    )
    run(
        ["npx", "sls", *args, "--stage", stage],
        cwd=APP_COPY,
        extra_env=extra_env,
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
    """Minimal HTTP client for the emulated Function URL.

    Connects to 127.0.0.1:4566 directly and sends the Function URL
    host in the Host header, so no wildcard DNS for the emulated
    hostname is required on the host machine. X-Forwarded-Proto
    simulates the HTTPS termination a real Function URL provides,
    which Django's secure-cookie and CSRF settings expect.
    """

    def __init__(self, base_url: str) -> None:
        parsed = urllib.parse.urlparse(base_url)
        self.host = parsed.hostname or ""
        self.port = parsed.port or 4566
        self.cookies: dict[str, str] = {}

    def request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        content_type: str | None = None,
    ) -> tuple[int, dict[str, str], str]:
        headers = {
            "Host": f"{self.host}:{self.port}",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": self.host,
            "Origin": f"https://{self.host}",
            "Referer": f"https://{self.host}{path}",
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
                pair = header.split(";", 1)[0]
                if "=" in pair:
                    name, value = pair.split("=", 1)
                    self.cookies[name.strip()] = value.strip()
            return response.status, response_headers, text
        finally:
            connection.close()


def csrf_token(html: str) -> str:
    match = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', html)
    if not match:
        raise HarnessError("CSRF token not found in Admin page.")
    return match.group(1)


def check_stage(stage: str, url: str) -> None:
    log(f"Checking {stage} Function URL: {url}")
    client = FunctionUrlClient(url)

    status, _, body = client.request("GET", "/")
    if status != 200 or "Hello" not in body:
        raise HarnessError(f"{stage} hello view failed: HTTP {status}: {body[:300]}")
    log(f"  hello view ok (HTTP {status})")

    status, _, body = client.request("GET", "/admin/login/?next=/admin/")
    if status != 200:
        raise HarnessError(f"{stage} Admin login page failed: HTTP {status}")
    username = ssm_value(f"/{stage}/django/superuser-username")
    password = ssm_value(f"/{stage}/django/superuser-password")
    form = urllib.parse.urlencode(
        {
            "csrfmiddlewaretoken": csrf_token(body),
            "username": username,
            "password": password,
            "next": "/admin/",
        }
    ).encode()
    status, headers, body = client.request(
        "POST", "/admin/login/?next=/admin/", form,
        "application/x-www-form-urlencoded",
    )
    if status not in (301, 302):
        raise HarnessError(
            f"{stage} Admin login failed: HTTP {status}: {body[:300]}"
        )
    log("  Admin login ok")

    status, _, body = client.request("GET", "/admin/app/category/add/")
    if status != 200:
        raise HarnessError(f"{stage} Admin add page failed: HTTP {status}")
    boundary = "----floci-harness-boundary"
    parts = [
        f"--{boundary}\r\nContent-Disposition: form-data; "
        f'name="csrfmiddlewaretoken"\r\n\r\n{csrf_token(body)}\r\n',
        f"--{boundary}\r\nContent-Disposition: form-data; "
        f'name="name"\r\n\r\nLocal harness {stage}\r\n',
        f"--{boundary}\r\nContent-Disposition: form-data; "
        f'name="description"\r\n\r\nUploaded by the Floci harness\r\n',
        f"--{boundary}\r\nContent-Disposition: form-data; "
        f'name="image"; filename="harness-{stage}.png"\r\n'
        "Content-Type: image/png\r\n\r\n",
    ]
    payload = "".join(parts).encode() + PNG_1X1 + f"\r\n--{boundary}--\r\n".encode()
    status, headers, body = client.request(
        "POST", "/admin/app/category/add/", payload,
        f"multipart/form-data; boundary={boundary}",
    )
    if status not in (301, 302):
        raise HarnessError(
            f"{stage} Admin image upload failed: HTTP {status}: {body[:500]}"
        )
    log("  Admin image upload accepted")

    bucket_parameter = (
        "/staging/bucket/db" if stage == "staging" else "/production/bucket/storage"
    )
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


def teardown(state: dict) -> None:
    log("Tearing down (Serverless remove, Terraform destroy, Floci down)")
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
            failures.append(str(error))
            deployed = []
    for stage in reversed(deployed):
        try:
            sls(stage, "remove")
        except HarnessError as error:
            failures.append(str(error))
    for stage in reversed(state.get("applied", [])):
        try:
            terraform(stage, "destroy", "-auto-approve")
        except HarnessError as error:
            failures.append(str(error))
    result = compose("down", "-v", "--remove-orphans", check=False)
    if result.returncode != 0:
        failures.append("docker compose down failed")
    save_state({"applied": [], "deployed": []})
    if failures:
        raise HarnessError("Teardown incomplete: " + "; ".join(failures))
    # Generated Serverless artifacts and Terraform state can contain
    # the emulator secrets. They are only needed to retry a failed
    # teardown, so remove them once teardown has succeeded. The log
    # stays clean: captured SSM output is never written to it.
    shutil.rmtree(APP_COPY / ".serverless", ignore_errors=True)
    if SSM_METADATA_FILE.exists():
        SSM_METADATA_FILE.unlink()
    for stage in STAGES:
        for state_path in (WORK / "terraform" / stage).glob("terraform.tfstate*"):
            state_path.unlink()
    RESOLVED_SSM_ENV.clear()
    log("Teardown complete. Log kept at local/.work/harness.log")


def run_harness(keep: bool) -> None:
    guard_environment()
    check_prerequisites()
    state = load_state()
    if state.get("applied") or state.get("deployed"):
        raise HarnessError(
            "A previous harness run is still up. Tear it down first "
            "with the --teardown option, then re-run."
        )
    if port_in_use():
        raise HarnessError(
            "127.0.0.1:4566 is already in use. Stop the other process "
            "(or run --teardown if it is a previous harness) and re-run."
        )
    WORK.mkdir(parents=True, exist_ok=True)
    if LOG_FILE.exists():
        LOG_FILE.unlink()
    log(f"Starting Floci {FLOCI_IMAGE} on {ENDPOINT} (loopback only)")
    state = {"applied": [], "deployed": []}
    save_state(state)
    try:
        compose("up", "-d")
        wait_for_floci()
        prepare_copies()
        for stage in STAGES:
            log(f"Terraform apply ({stage}) against Floci")
            # Record intent first so a partial apply is still torn down.
            state["applied"].append(stage)
            save_state(state)
            terraform(stage, "init")
            terraform(stage, "apply", "-auto-approve")
        resolve_ssm_references()
        log("Installing Serverless Framework dependencies (npm ci)")
        run(["npm", "ci"], cwd=APP_COPY)
        for stage in STAGES:
            log(f"Deploying {stage} container function (first pass)")
            if stage not in state["deployed"]:
                # Record intent first so a partial deploy is removed.
                state["deployed"].append(stage)
                save_state(state)
            sls(stage, "deploy")
            url = function_url(stage)
            host = urllib.parse.urlparse(url).hostname or ""
            if not host:
                raise HarnessError(f"Could not parse Function URL host: {url}")
            log(f"Redeploying {stage} with ALLOWED_HOSTS={host}")
            sls(stage, "deploy", allowed_host=host)
            invoke_command(stage, "migrate")
            if stage == "production":
                invoke_command(stage, "collectstatic")
            invoke_command(stage, "createsuperuser")
            check_stage(stage, url)
        log("All harness checks passed for staging and production.")
    except BaseException:
        if keep:
            log("Run failed; --keep set, leaving Floci up for inspection.")
            log("Tear down later with the --teardown option.")
        else:
            try:
                teardown(state)
            except HarnessError as teardown_error:
                log(f"WARNING: {teardown_error}")
        raise
    if keep:
        log("--keep set: Floci left running for inspection.")
        log("Tear down later with the --teardown option.")
    else:
        teardown(state)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--keep",
        action="store_true",
        help="leave Floci running after the run for inspection",
    )
    parser.add_argument(
        "--teardown",
        action="store_true",
        help="tear down a previous --keep run and exit",
    )
    args = parser.parse_args()
    try:
        guard_environment()
        if args.teardown:
            check_prerequisites()
            teardown(load_state())
        else:
            run_harness(keep=args.keep)
    except HarnessError as error:
        print(f"\n[floci-harness] FAILED: {error}", file=sys.stderr)
        print(
            "[floci-harness] Full log: local/.work/harness.log. "
            "If reporting this, paste the failing stage output and "
            "the last 50 log lines.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
