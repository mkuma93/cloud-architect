"""Render an assessment diagram using the installed Archify CLI."""

import json
import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory


def deliver_archify(spec: dict) -> bytes:
    node = shutil.which("node")
    cli = Path(os.environ.get(
        "CLOUD_ARCHITECT_ARCHIFY_CLI",
        str(Path.home() / ".codex/skills/archify/bin/archify.mjs"),
    )).expanduser()
    if not node or not cli.is_file():
        raise RuntimeError("Archify needs Node.js and an installed Archify CLI. Set CLOUD_ARCHITECT_ARCHIFY_CLI if needed.")

    with TemporaryDirectory(prefix="cloudarchitect-archify-") as directory:
        candidate = Path(directory) / "diagram.json"
        output = Path(directory) / "diagram.html"
        candidate.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
        try:
            result = subprocess.run(
                [node, str(cli.resolve()), "deliver", "architecture", str(candidate), str(output),
                 "--quality", spec["meta"]["quality_profile"], "--json"],
                capture_output=True, timeout=25, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError("Archify could not finish rendering this view.") from exc
        if result.returncode or not output.is_file():
            raise RuntimeError("Archify could not validate this view. The evidence diagram and Archify JSON are still available.")
        return output.read_bytes()
