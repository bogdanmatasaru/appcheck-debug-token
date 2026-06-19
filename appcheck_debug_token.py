#!/usr/bin/env python3
"""Manage Firebase App Check **debug tokens** for any project, from the CLI.

The `firebase` CLI has no command for debug tokens, so this wraps the App Check
REST API using a `gcloud` access token. Works for any project/app: everything
is a parameter. If you omit the app id it is resolved via `firebase apps:list`;
if you omit the token it is extracted from a booted iOS Simulator's logs.

Every step is sanity-checked (dependencies, auth, project, app, API, perms,
token format) and writes are verified by reading the token back.

Examples:
    appcheck-debug-token list   -p my-project
    appcheck-debug-token add    -p my-project -b com.example.app
    appcheck-debug-token add    -p my-project -t 1B2C3D4E-...-0011223344FF -n my-sim
    appcheck-debug-token delete -p my-project -a 1:1234567890:ios:abc123 -n my-sim
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

API_ROOT = "https://firebaseappcheck.googleapis.com/v1"
APP_CHECK_SERVICE = "firebaseappcheck.googleapis.com"
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
APP_ID_RE = re.compile(r"^1:\d+:(ios|android|web):[0-9A-Za-z]+$")
SIM_LOG_PREDICATE = 'eventMessage CONTAINS[c] "App Check debug token"'


# --------------------------------------------------------------------------- #
# Logging (stderr; stdout stays clean for machine-readable output)
# --------------------------------------------------------------------------- #
class _Log:
    _C = (
        {"b": "\033[34m", "g": "\033[32m", "y": "\033[33m", "r": "\033[31m", "0": "\033[0m"}
        if sys.stderr.isatty()
        else {k: "" for k in "bgyr0"}
    )

    def info(self, msg: str) -> None:
        print(f"{self._C['b']}•{self._C['0']} {msg}", file=sys.stderr)

    def ok(self, msg: str) -> None:
        print(f"{self._C['g']}✓{self._C['0']} {msg}", file=sys.stderr)

    def warn(self, msg: str) -> None:
        print(f"{self._C['y']}!{self._C['0']} {msg}", file=sys.stderr)


log = _Log()


class AppCheckError(Exception):
    """A user-facing failure with a clear message (no stack trace)."""


# --------------------------------------------------------------------------- #
# Small process / HTTP helpers
# --------------------------------------------------------------------------- #
def _run(cmd: list[str]) -> str:
    """Run a command, returning stripped stdout; raise on non-zero exit."""
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    except FileNotFoundError as exc:
        raise AppCheckError(f"Command not found: {cmd[0]}") from exc
    except subprocess.CalledProcessError as exc:
        raise AppCheckError(f"`{' '.join(cmd)}` failed: {exc.stderr.strip() or exc.stdout.strip()}") from exc
    return result.stdout.strip()


def _require_commands(*commands: str) -> None:
    missing = [c for c in commands if shutil.which(c) is None]
    if missing:
        raise AppCheckError(f"Required command(s) not in PATH: {', '.join(missing)}")


@dataclass
class _Response:
    status: int
    body: dict[str, Any]


def _api(method: str, url: str, token: str, quota_project: str, payload: dict | None = None) -> _Response:
    """Call the App Check REST API. Returns status + parsed JSON (never raises
    on HTTP errors — the caller decides what each status means)."""
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            # REQUIRED with user ADC, else 403 "requires a quota project".
            "X-Goog-User-Project": quota_project,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request) as resp:
            raw = resp.read()
            return _Response(resp.status, json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            body = {"raw": raw.decode(errors="replace")}
        return _Response(exc.code, body)
    except urllib.error.URLError as exc:
        raise AppCheckError(f"Network error calling App Check API: {exc.reason}") from exc


def _api_error(resp: _Response) -> str:
    """Human-readable message from an App Check error response."""
    return resp.body.get("error", {}).get("message") or json.dumps(resp.body)


# --------------------------------------------------------------------------- #
# Resolution + checks
# --------------------------------------------------------------------------- #
def gcloud_access_token() -> str:
    log.info("Checking gcloud auth…")
    token = _run(["gcloud", "auth", "print-access-token"])
    if not token:
        raise AppCheckError("Empty access token — run: gcloud auth login")
    log.ok("gcloud access token acquired")
    return token


def resolve_project(project: str) -> tuple[str, str]:
    """Return (project_id, project_number) from either an id or a number."""
    log.info(f"Resolving project '{project}'…")
    if project.isdigit():
        number = project
        project_id = _run(
            ["gcloud", "projects", "list", f"--filter=projectNumber={number}", "--format=value(projectId)"]
        ).splitlines()
        if not project_id or not project_id[0]:
            raise AppCheckError(f"No project found with number {number} (check access)")
        project_id = project_id[0]
    else:
        project_id = project
        number = _run(["gcloud", "projects", "describe", project_id, "--format=value(projectNumber)"])
        if not number:
            raise AppCheckError(f"Could not resolve project number for '{project_id}'")
    log.ok(f"Project: {project_id} (number {number})")
    return project_id, number


def ensure_api_enabled(project_id: str) -> None:
    log.info(f"Checking {APP_CHECK_SERVICE} is enabled…")
    enabled = _run(
        ["gcloud", "services", "list", "--enabled", "--project", project_id, "--format=value(config.name)"]
    ).splitlines()
    if APP_CHECK_SERVICE in enabled:
        log.ok("App Check API enabled")
        return
    log.warn("App Check API not enabled — enabling…")
    _run(["gcloud", "services", "enable", APP_CHECK_SERVICE, "--project", project_id])
    log.ok("App Check API enabled")


def resolve_app_id(project_id: str, platform: str) -> str:
    log.info(f"No --app given; resolving a {platform} app via 'firebase apps:list'…")
    _require_commands("firebase")
    raw = _run(["firebase", "apps:list", "--project", project_id, "--json"])
    apps = [
        a
        for a in json.loads(raw).get("result", [])
        if a.get("platform", "").lower() == platform.lower()
    ]
    if not apps:
        raise AppCheckError(f"No {platform} app found in '{project_id}' — pass --app explicitly")
    if len(apps) > 1:
        listing = "\n".join(f"    {a['appId']}  {a.get('displayName') or ''}" for a in apps)
        raise AppCheckError(f"Multiple {platform} apps — pass --app:\n{listing}")
    log.ok(f"Resolved app: {apps[0]['appId']}")
    return apps[0]["appId"]


def extract_token_from_simulator(udid: str | None, bundle_id: str | None) -> str:
    log.info("No --token given; extracting from a booted Simulator…")
    _require_commands("xcrun")
    if not udid:
        booted = _run(["xcrun", "simctl", "list", "devices", "booted"])
        match = re.search(r"\b[0-9A-Fa-f-]{36}\b", booted)
        if not match:
            raise AppCheckError("No booted Simulator — boot one, or pass --udid / --token")
        udid = match.group(0)
    log.ok(f"Simulator: {udid}")

    if bundle_id:
        log.info(f"Relaunching {bundle_id} to force the token to print…")
        subprocess.run(["xcrun", "simctl", "terminate", udid, bundle_id], capture_output=True, text=True)
        _run(["xcrun", "simctl", "launch", udid, bundle_id])
        time.sleep(4)

    logs = _run(
        ["xcrun", "simctl", "spawn", udid, "log", "show", "--last", "5m", "--predicate", SIM_LOG_PREDICATE]
    )
    matches = UUID_RE.findall(logs)
    if not matches:
        raise AppCheckError("No debug token in the last 5m of logs — launch the app (or pass --bundle / --token)")
    log.ok("Extracted token from logs")
    return matches[-1]


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #
@dataclass
class AppCheckClient:
    access_token: str
    project_id: str
    project_number: str
    app_id: str

    @property
    def _tokens_url(self) -> str:
        return f"{API_ROOT}/projects/{self.project_number}/apps/{self.app_id}/debugTokens"

    def list_tokens(self) -> list[dict[str, Any]]:
        """List debug tokens — also our cheapest authorized read (verifies app
        exists + caller has access)."""
        resp = _api("GET", self._tokens_url, self.access_token, self.project_id)
        if resp.status == 403:
            raise AppCheckError(
                f"403 Forbidden — your account lacks App Check admin on '{self.project_id}', "
                f"or the quota project is wrong.\n  {_api_error(resp)}"
            )
        if resp.status == 404:
            raise AppCheckError(f"404 — app '{self.app_id}' not found in '{self.project_id}'")
        if resp.status != 200:
            raise AppCheckError(f"Listing tokens failed (HTTP {resp.status}): {_api_error(resp)}")
        # NOTE: the API never returns the token VALUE (write-only), only name +
        # displayName — so de-duplication is by displayName.
        return resp.body.get("debugTokens", [])

    def create_token(self, display_name: str, token: str) -> str:
        resp = _api(
            "POST",
            self._tokens_url,
            self.access_token,
            self.project_id,
            {"displayName": display_name, "token": token},
        )
        if resp.status != 200:
            raise AppCheckError(f"Registration failed (HTTP {resp.status}): {_api_error(resp)}")
        return resp.body.get("name", "").split("/")[-1]

    def delete_token(self, resource_name: str) -> None:
        resp = _api("DELETE", f"{API_ROOT}/{resource_name}", self.access_token, self.project_id)
        if resp.status != 200:
            raise AppCheckError(f"Delete failed (HTTP {resp.status}): {_api_error(resp)}")


def build_client(args: argparse.Namespace) -> AppCheckClient:
    """Shared setup for every subcommand: deps, auth, project, API, app, access."""
    _require_commands("gcloud")
    access_token = gcloud_access_token()
    project_id, project_number = resolve_project(args.project)
    ensure_api_enabled(project_id)
    app_id = args.app or resolve_app_id(project_id, args.platform)
    if not APP_ID_RE.match(app_id):
        log.warn(f"App id '{app_id}' has an unusual shape — continuing")
    client = AppCheckClient(access_token, project_id, project_number, app_id)
    return client


# --------------------------------------------------------------------------- #
# Subcommands
# --------------------------------------------------------------------------- #
def cmd_list(args: argparse.Namespace) -> int:
    client = build_client(args)
    tokens = client.list_tokens()
    log.ok(f"Access OK — {len(tokens)} debug token(s) for {client.app_id}:")
    if not tokens:
        print("(none)")
    for tok in sorted(tokens, key=lambda t: t.get("updateTime", "")):
        print(f"  {tok.get('updateTime', '?'):26}  {tok.get('displayName', '?')}")
    return 0


def cmd_delete(args: argparse.Namespace) -> int:
    client = build_client(args)
    match = next((t for t in client.list_tokens() if t.get("displayName") == args.name), None)
    if not match:
        raise AppCheckError(f"No debug token with displayName '{args.name}'")
    if args.dry_run:
        log.ok(f"[dry-run] would delete '{args.name}' ({match['name'].split('/')[-1]})")
        return 0
    client.delete_token(match["name"])
    log.ok(f"Deleted debug token '{args.name}'")
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    client = build_client(args)
    existing = client.list_tokens()
    log.ok(f"Access OK ({len(existing)} existing token(s))")

    token = args.token or extract_token_from_simulator(args.udid, args.bundle)
    if not UUID_RE.fullmatch(token):
        raise AppCheckError(f"Token '{token}' is not a valid UUID")
    log.ok(f"Token format valid: {token}")

    name = args.name or f"{os.uname().nodename.split('.')[0]}-{datetime.now(timezone.utc):%Y%m%d-%H%M}"
    if any(t.get("displayName") == name for t in existing):
        log.warn(f"A token named '{name}' already exists — pass a different --name to avoid duplicates")

    if args.dry_run:
        log.ok(f"[dry-run] all checks passed — would register {{name: '{name}', token: '{token}'}}")
        return 0

    log.info(f"Registering '{name}' on {client.app_id}…")
    resource = client.create_token(name, token)
    log.ok(f"Registered (resource: {resource})")

    log.info("Verifying…")
    if not any(t.get("displayName") == name for t in client.list_tokens()):
        raise AppCheckError("POST returned 200 but the token is not in the list — investigate")
    log.ok(f"Verified — '{name}' is registered for {client.app_id}.")
    print(token)  # machine-readable: the registered token on stdout
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="appcheck-debug-token",
        description="Manage Firebase App Check debug tokens for any project.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-p", "--project", required=True, help="GCP/Firebase project id OR number")
    common.add_argument("-a", "--app", help="Firebase App ID (1:NUM:ios:HEX); auto-resolved if omitted")
    common.add_argument("--platform", default="ios", choices=["ios", "android", "web"], help="app platform for resolution")
    common.add_argument("--dry-run", action="store_true", help="run all checks but make no changes")

    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", parents=[common], help="list debug tokens (read-only)")
    p_list.set_defaults(func=cmd_list)

    p_add = sub.add_parser("add", parents=[common], help="register a debug token")
    p_add.add_argument("-t", "--token", help="debug token UUID; auto-extracted from a sim if omitted")
    p_add.add_argument("-n", "--name", help="display name (default: <host>-<UTC date>)")
    p_add.add_argument("-b", "--bundle", help="bundle id to relaunch on the sim to print the token")
    p_add.add_argument("-u", "--udid", help="Simulator UDID (default: the booted one)")
    p_add.set_defaults(func=cmd_add)

    p_del = sub.add_parser("delete", parents=[common], help="delete a debug token by display name")
    p_del.add_argument("-n", "--name", required=True, help="display name of the token to delete")
    p_del.set_defaults(func=cmd_delete)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except AppCheckError as exc:
        print(f"{_Log._C['r']}✗ {exc}{_Log._C['0']}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


def _entrypoint() -> None:
    """Console-script entry point (see pyproject.toml)."""
    sys.exit(main())


if __name__ == "__main__":
    sys.exit(main())
