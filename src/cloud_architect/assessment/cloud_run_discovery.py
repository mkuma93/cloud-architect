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
SAFE_SETTING = re.compile(r"\d+(?:\.\d+)?(?:m|[GM]i|s)?")
SETTINGS = ("cpu", "memory", "concurrency", "min-instances", "max-instances", "timeout")


def _flag(args: list[str], name: str) -> str:
    for index, arg in enumerate(args):
        if arg.startswith(f"{name}="):
            return arg.split("=", 1)[1]
        if arg == name and index + 1 < len(args):
            return args[index + 1]
    return ""


def script_targets(text: str, source: str) -> list[dict]:
    variables: dict[str, str] = {}
    results = []

    def resolve(token: str) -> str | None:
        expanded = DEFAULT.sub(r"\1", token)
        expanded = VARIABLE.sub(lambda match: variables.get(match[1] or match[2], "$"), expanded)
        return expanded if IDENTIFIER.fullmatch(expanded) else None

    lines = iter(enumerate(text.splitlines(), start=1))
    for line_number, line in lines:
        if match := ASSIGNMENT.fullmatch(line):
            name, token = match.groups()
            value = resolve(token.strip("\"'"))
            if value:
                variables[name] = value
            else:
                variables.pop(name, None)
        match = DEPLOY.fullmatch(line)
        if not match:
            continue
        command = match[1]
        while command.endswith("\\"):
            command = command[:-1] + " " + next(lines, (0, ""))[1].strip()
        try:
            args = shlex.split(command, comments=True)
        except ValueError:
            continue
        if not args:
            continue

        service, project, region = (
            resolve(value) for value in (args[0], _flag(args, "--project"), _flag(args, "--region"))
        )
        results.append({
            "service": service, "project": project, "region": region,
            "source": source, "line": line_number,
            "script_settings": {
                key: value for key in SETTINGS
                if (value := _flag(args, f"--{key}")) and SAFE_SETTING.fullmatch(value)
            },
        })
    return results


def discover_cloud_run_targets(root: Path) -> list[dict]:
    targets = []
    seen = set()
    for item in discover_workspace_files(root):
        if item.path.suffix not in {".sh", ".bash"}:
            continue
        try:
            text = item.path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        for target in script_targets(text, item.source):
            identity = (target["project"], target["region"], target["service"])
            if all(identity) and identity in seen:
                continue
            seen.add(identity)
            targets.append(target)
            if len(targets) == 8:
                return targets
    return targets
