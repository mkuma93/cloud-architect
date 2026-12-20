"""Share the Vertex AI model adapter between assessment entry points."""

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from google import genai
from google.genai import types

SCHEMA_KEYS = {
    "type", "description", "enum", "items", "properties", "required", "anyOf",
}
LOW_LATENCY_FLASH = {"gemini-3.7-flash", "gemini-3.8-flash"}


def vertex_json_schema(schema: dict) -> dict:
    """Use a compact wire schema compatible with Vertex's structured decoder."""
    return _wire_schema(schema, schema.get("$defs", {}))


def _resolve_schema(schema: dict, definitions: dict) -> dict:
    return definitions[schema["$ref"].rsplit("/", 1)[-1]] if "$ref" in schema else schema


def _wire_schema(schema: dict, definitions: dict) -> dict:
    schema = _resolve_schema(schema, definitions)
    if isinstance(schema.get("additionalProperties"), dict):
        return {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "value": _wire_schema(schema["additionalProperties"], definitions),
                },
                "required": ["key", "value"],
            },
        }
    output = {}
    for key, value in schema.items():
        if key not in SCHEMA_KEYS:
            continue
        if key == "properties":
            output[key] = {name: _wire_schema(child, definitions) for name, child in value.items()}
        elif key == "items" and isinstance(value, dict):
            output[key] = _wire_schema(value, definitions)
        elif key == "anyOf":
            output[key] = [_wire_schema(child, definitions) for child in value]
        else:
            output[key] = value
    return output


def _restore_maps(value, schema: dict, definitions: dict):
    schema = _resolve_schema(schema, definitions)
    if value is None:
        return None
    if "anyOf" in schema:
        options = [_resolve_schema(item, definitions) for item in schema["anyOf"]]
        option = next((item for item in options if item.get("type") != "null"), {})
        return _restore_maps(value, option, definitions)
    additional = schema.get("additionalProperties")
    if isinstance(additional, dict) and isinstance(value, list):
        restored = {}
        for item in value:
            key = item["key"]
            if key in restored:
                raise ValueError("The model returned duplicate setting or dependency keys.")
            restored[key] = _restore_maps(item["value"], additional, definitions)
        return restored
    if isinstance(value, dict):
        fields = schema.get("properties", {})
        return {key: _restore_maps(item, fields.get(key, {}), definitions) for key, item in value.items()}
    if isinstance(value, list):
        return [_restore_maps(item, schema.get("items", {}), definitions) for item in value]
    return value


class VertexReasoner:
    def __init__(self, client: genai.Client, model: str) -> None:
        self.client = client
        self.model = model

    def __call__(self, prompt: str) -> str:
        return self._generate(prompt)

    def structured(self, prompt: str, schema: dict, *, fast: bool = False) -> str:
        raw = self._generate(prompt, vertex_json_schema(schema), fast=fast)
        try:
            return json.dumps(_restore_maps(json.loads(raw), schema, schema.get("$defs", {})))
        except (KeyError, TypeError, ValueError):
            raise ValueError("Vertex AI returned a response that could not be decoded against the requested schema.") from None

    def _generate(self, prompt: str, schema: dict | None = None, *, fast: bool = False) -> str:
        thinking = (
            types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW)
            if fast and self.model in LOW_LATENCY_FLASH else None
        )
        response = self.client.models.generate_content(
            model=self.model,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json", response_json_schema=schema, thinking_config=thinking,
            ),
        )
        if not response.text:
            raise RuntimeError("Vertex AI returned no assessment text.")
        return response.text


def request_json(reason: Callable[[str], str], prompt: str, schema: dict, *, fast: bool = False) -> str:
    if isinstance(reason, VertexReasoner):
        return reason.structured(prompt, schema, fast=fast)
    return reason(f"{prompt}\n\nResponse schema: {json.dumps(schema)}")


@contextmanager
def vertex_reasoner(project: str, location: str, model: str) -> Iterator[VertexReasoner]:
    with genai.Client(vertexai=True, project=project, location=location) as client:
        yield VertexReasoner(client, model)
