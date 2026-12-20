import json

import pytest

from cloud_architect.assessment import kubeflow_compiler


def test_compiler_preserves_dependency_and_returns_both_formats(monkeypatch):
    recipe = kubeflow_compiler.PipelineRecipe.model_validate({
        "name": "daily-model",
        "stages": [
            {"id": "prepare", "image": "registry.example/prepare:v1"},
            {"id": "train", "image": "registry.example/train:v1", "depends_on": ["prepare"]},
        ],
    })
    yaml = "schemaVersion: 2.1.0\npipelineInfo:\n  name: daily-model\nroot: {}\n"

    def run(source, image, *, writable_tmp):
        assert image.endswith(":2.15.2")
        assert writable_tmp
        assert "step_1.after(step_0)" in source
        assert "registry.example/train:v1" in source
        return yaml

    monkeypatch.delenv("ASSESSMENT_KFP_COMPILER_IMAGE", raising=False)
    monkeypatch.setattr(kubeflow_compiler, "run_offline_python", run)
    json_spec, yaml_spec = kubeflow_compiler.compile_pipeline(recipe)
    assert json.loads(json_spec)["pipelineInfo"]["name"] == "daily-model"
    assert yaml_spec == yaml


def test_compiler_rejects_cycles_before_execution():
    with pytest.raises(ValueError, match="directed acyclic graph"):
        kubeflow_compiler.PipelineRecipe.model_validate({
            "name": "cyclic-pipeline",
            "stages": [
                {"id": "prepare", "image": "registry.example/prepare:v1", "depends_on": ["train"]},
                {"id": "train", "image": "registry.example/train:v1", "depends_on": ["prepare"]},
            ],
        })
