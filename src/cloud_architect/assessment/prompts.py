"""Read operator-managed model instructions and record their versions."""

import json
import os
from functools import cache
from hashlib import sha256
from pathlib import Path

DEFAULT_REGISTRY = Path(__file__).with_name("prompt_registry.json")


@cache
def _load_registry(path: Path) -> dict[str, dict[str, str]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data:
        raise ValueError("The prompt registry must be a non-empty JSON object.")
    for name, entry in data.items():
        if not isinstance(entry, dict) or any(
            not isinstance(entry.get(key), str) or not entry[key].strip()
            for key in ("version", "instructions")
        ):
            raise ValueError(f"Prompt {name} needs a version and instructions.")
    return data


def _registry() -> dict[str, dict[str, str]]:
    return _load_registry(Path(os.environ.get("CLOUDARCHITECT_PROMPT_REGISTRY") or DEFAULT_REGISTRY))


def prompt_text(name: str) -> str:
    try:
        return _registry()[name]["instructions"]
    except KeyError as exc:
        raise ValueError(f"The prompt registry is missing '{name}'.") from exc


def prompt_manifest() -> dict[str, dict[str, str]]:
    return {
        name: {
            "version": entry["version"],
            "content_sha256": sha256(entry["instructions"].encode()).hexdigest(),
        }
        for name, entry in _registry().items()
    }
