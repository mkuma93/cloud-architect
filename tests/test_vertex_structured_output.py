from types import SimpleNamespace

from cloud_architect.assessment.validation import AssessmentReport
from cloud_architect.assessment.vertex import VertexReasoner, request_json


def test_vertex_receives_assessment_schema_as_generation_config():
    def generate_content(*, model, contents, config):
        assert model == "gemini-test"
        assert contents == "Assess the workload."
        assert config.response_mime_type == "application/json"
        schema = config.response_json_schema
        settings = schema["properties"]["resources"]["items"]["properties"]["settings"]
        assert settings["type"] == "array"
        assert settings["items"]["required"] == ["key", "value"]
        return SimpleNamespace(text='{"resources":[{"settings":[{"key":"region","value":{"value":"global"}}]}]}')

    client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    reason = VertexReasoner(client, "gemini-test")
    result = request_json(reason, "Assess the workload.", AssessmentReport.model_json_schema())
    assert result == '{"resources": [{"settings": {"region": {"value": "global"}}}]}'


def test_preliminary_flash_requests_use_low_thinking_without_changing_final_requests():
    received = []

    def generate_content(*, model, contents, config):
        received.append(config.thinking_config)
        return SimpleNamespace(text='{"answer":"Ready"}')

    client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    reason = VertexReasoner(client, "gemini-3.8-flash")
    schema = {"type": "object"}
    request_json(reason, "Plan the assessment.", schema, fast=True)
    request_json(reason, "Write the final assessment.", schema)
    assert received[0].thinking_level.value == "LOW"
    assert received[1] is None
