"""Resolve static Cloud Run service targets from shell deployment scripts."""

import re
import shlex
from pathlib import Path

from ..services.workspace_loader import discover_workspace_files

DEPLOY = re.compile(r"^\s*gcloud\s+(?:(?:alpha|beta)\s+)?run\s+deploy\s+(.+)$")
ASSIGNMENT = re.compile(r"^\s*(?:export\s+)?([A-Z_][A-Z0-9_]*)=(.*?)\s*$")
VARIABLE = re.compile(r"\$(?:\{([A-Z_][A-Z0-9_]*)\}|([A-Z_][A-Z0-9_]*))")
DEFAULT = re.compile(r"\$\{[A-Z_][A-Z0-9_]*:-([a-z0-9-]+)\}")
IDENTIFIER = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
SERVICE_ACCOUNT = re.compile(r"[a-z0-9-]+@[a-z0-9.-]+\.iam\.gserviceaccount\.com")
ROLE = re.compile(r"(?:roles/[A-Za-z0-9_.]+|(?:projects|organizations)/[a-zA-Z0-9-]+/roles/[A-Za-z0-9_]+)")
SAFE_SETTING = re.compile(r"\d+(?:\.\d+)?(?:m|[GM]i|s)?")
SETTINGS = ("cpu", "memory", "concurrency", "min-instances", "max-instances", "timeout")


def _flag(args: list[str], name: str) -> str:
    for index, arg in enumerate(args):
        if arg.startswith(f"{name}="):
            return arg.split("=", 1)[1]
        if arg == name and index + 1 < len(args):
            return args[index + 1]
    return ""


def _script_evidence(text: str, source: str) -> tuple[list[dict], list[dict]]:
    variables: dict[str, str] = {}
    results = []
    grants = []
    loop_roles: dict[str, list[str]] = {}

    def expand(token: str) -> str:
        expanded = DEFAULT.sub(r"\1", token)
        return VARIABLE.sub(lambda match: variables.get(match[1] or match[2], "$"), expanded)

    def resolve(token: str) -> str | None:
        expanded = expand(token)
        return expanded if IDENTIFIER.fullmatch(expanded) else None

    commands = re.sub(r"\\\r?\n", lambda match: " " + "\x00", text)
    line_number = 1
    lines = commands.splitlines()
    for logical_line in lines:
        line = logical_line.replace("\x00", "")
        source_line = line_number
        line_number += 1 + logical_line.count("\x00")
        if match := ASSIGNMENT.fullmatch(line):
            name, token = match.groups()
            value = expand(token.strip("\"'"))
            if IDENTIFIER.fullmatch(value) or SERVICE_ACCOUNT.fullmatch(value):
                variables[name] = value
            else:
                variables.pop(name, None)
        if match := re.fullmatch(r"\s*for\s+([A-Z_][A-Z0-9_]*)\s+in\s+(.+?)\s*;?\s*", line):
            name, values = match.groups()
            loop_roles[name] = [value for value in values.split() if ROLE.fullmatch(value)]
        if line.strip() == "done":
            loop_roles.clear()
        if match := re.match(r"^\s*gcloud\s+(projects|run\s+jobs)\s+add-iam-policy-binding\s+(.+)", line):
            kind, command = match.groups()
            try:
                args = shlex.split(command, comments=True)
            except ValueError:
                continue
            member = expand(_flag(args, "--member"))
            principal = member.removeprefix("serviceAccount:")
            raw_role = _flag(args, "--role")
            variable = VARIABLE.fullmatch(raw_role)
            roles = loop_roles.get(variable[1] or variable[2], []) if variable else [expand(raw_role)]
            project = resolve(_flag(args, "--project") or (args[0] if kind == "projects" else ""))
            resource = resolve(args[0]) if args else None
            if project and resource and member.startswith("serviceAccount:") and SERVICE_ACCOUNT.fullmatch(principal):
                grants.extend({
                    "project": project, "resource": resource, "member": member, "role": role,
                    "scope": "project" if kind == "projects" else "cloud_run_job",
                    "region": resolve(_flag(args, "--region")),
                    "condition": expand(_flag(args, "--condition")) or None,
                    "source": source, "line": source_line,
                } for role in roles if ROLE.fullmatch(role))
        match = DEPLOY.fullmatch(line)
        if not match:
            continue
        try:
            args = shlex.split(match[1], comments=True)
        except ValueError:
            continue
        if not args:
            continue

        service, project, region = (
            resolve(value) for value in (args[0], _flag(args, "--project"), _flag(args, "--region"))
        )
        target = {
            "service": service, "project": project, "region": region,
            "source": source, "line": source_line,
            "script_settings": {
                key: value for key in SETTINGS
                if (value := _flag(args, f"--{key}")) and SAFE_SETTING.fullmatch(value)
            },
        }
        account = expand(_flag(args, "--service-account"))
        if SERVICE_ACCOUNT.fullmatch(account):
            target["runtime_service_account"] = account
        results.append(target)
    return results, grants


def script_targets(text: str, source: str) -> list[dict]:
    return _script_evidence(text, source)[0]


def discover_cloud_run_access(root: Path) -> tuple[list[dict], list[dict]]:
    targets = []
    grants = []
    seen = set()
    for item in discover_workspace_files(root):
        if item.path.suffix not in {".sh", ".bash"}:
            continue
        try:
            text = item.path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        script_services, script_grants = _script_evidence(text, item.source)
        grants.extend(script_grants[:max(0, 80 - len(grants))])
        for target in script_services:
            identity = (target["project"], target["region"], target["service"])
            if all(identity) and identity in seen:
                continue
            seen.add(identity)
            if len(targets) < 8:
                targets.append(target)
    return targets, grants


def discover_cloud_run_targets(root: Path) -> list[dict]:
    return discover_cloud_run_access(root)[0]
