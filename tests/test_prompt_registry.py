import json

from cloud_architect.assessment.prompts import (
    DEFAULT_REGISTRY,
    prompt_manifest,
    prompt_text,
)


def test_operator_can_replace_prompt_and_report_version(tmp_path, monkeypatch):
    original = prompt_manifest()["conversation"]
    registry = json.loads(DEFAULT_REGISTRY.read_text())
    registry["conversation"] = {"version": "1.1.0", "instructions": "Answer in two sentences."}
    path = tmp_path / "prompts.json"
    path.write_text(json.dumps(registry))
    monkeypatch.setenv("CLOUDARCHITECT_PROMPT_REGISTRY", str(path))
    assert prompt_text("conversation") == "Answer in two sentences."
    updated = prompt_manifest()["conversation"]
    assert updated["version"] == "1.1.0"
    assert updated["content_sha256"] != original["content_sha256"]
