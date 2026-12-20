"""Answer a focused assessment question from local workspace evidence."""

import json
import re
from collections.abc import Callable
from pathlib import PurePosixPath
from typing import Annotated, Literal

from llama_index.core.embeddings import BaseEmbedding
from pydantic import BaseModel, Field, StringConstraints

from ..services.hybrid_index import HybridWorkspaceIndex
from ..services.workspace import WorkspaceSession
from ..services.workspace_loader import load_workspace
from .prompts import prompt_text
from .python_route_evidence import python_route_evidence
from .validation import normalize_citation_fields, validation_summary
from .vertex import request_json

FindingText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)]
GCLOUD_COMMAND = re.compile(
    r"\bgcloud\s+(?:(?:alpha|beta)\s+)?(?P<group>[a-z][a-z0-9-]*)\b|\bgsutil\b"
)
DEPLOYMENT_ACTION = re.compile(r"\b(?:deploy|create|replace|update|apply|enable|submit)\b")
RUN_DEPLOY = re.compile(r"\bgcloud\s+run\s+deploy\b")
RUN_ENTRYPOINT = re.compile(r"^\s*--(?:command|args)(?:=|\s)")
PIPELINE_MARKER = re.compile(
    r"@dsl\.pipeline\b|\bkfp\.dsl\b|\bPipelineJob\s*\(|"
    r"[\"']?pipelineInfo[\"']?\s*:|\bReadFromPubSub\b|"
    r"\.trigger\(\s*processingTime=|\.readStream\b|\bPipelineOptions\b.*--streaming"
)


class WorkspaceTaskBrief(BaseModel):
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    decision: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    scope: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Finding(BaseModel):
    observation: FindingText
    evidence: list[FindingText] = Field(min_length=1)


class ServiceFinding(BaseModel):
    id: FindingText
    name: FindingText
    service_type: FindingText
    evidence: list[FindingText] = Field(min_length=1)
    layer: Literal["application", "infrastructure"] = "infrastructure"


class ConnectionFinding(BaseModel):
    source: FindingText
    target: FindingText
    operation: FindingText
    evidence: list[FindingText] = Field(min_length=1)
    kind: Literal["interaction", "hosting", "local_call"] = "interaction"


class WorkspaceFindings(BaseModel):
    findings: list[Finding] = Field(max_length=5)
    unknowns: list[FindingText] = Field(max_length=4)
    services: list[ServiceFinding] = Field(default_factory=list, max_length=20)
    connections: list[ConnectionFinding] = Field(default_factory=list, max_length=26)


class WorkspaceConnections(BaseModel):
    stages: list[ServiceFinding] = Field(default_factory=list, max_length=12)
    connections: list[ConnectionFinding] = Field(max_length=26)


def _read_evidence_reply(model, raw: str):
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return model.model_validate_json(raw)
    if isinstance(payload, dict):
        for key in ("findings", "services", "stages", "connections"):
            items = payload.get(key, [])
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and not item.get("evidence"):
                        item["evidence"] = ["INVALID_REFERENCE"]
    return model.model_validate(normalize_citation_fields(payload))


def investigate_workspace(
    workspace: WorkspaceSession,
    plan_task: Callable[[], WorkspaceTaskBrief],
    embed_model: BaseEmbedding,
    reason: Callable[[str], str],
) -> tuple[WorkspaceFindings, dict]:
    documents = [doc for doc in load_workspace(workspace) if doc.text.strip()]
    if not documents:
        return WorkspaceFindings(findings=[], unknowns=[]), {}

    brief = plan_task()
    index = HybridWorkspaceIndex(documents, embed_model)
    indexed_hits = index.retrieve(f"{brief.question}\n{brief.scope}", vector_limit=4, graph_limit=3)
    architecture_hits = index.retrieve(
        "application architecture Cloud Run Pub/Sub publisher subscriber Cloud Storage bucket "
        "database API client service messaging upload download dependencies deployment",
        vector_limit=5, graph_limit=2,
    )
    workflow_hits = index.retrieve(
        "application workflow entry point request processing pipeline domain logic data flow "
        "decision routing branching stages inputs outputs feedback indexing calibration inference "
        "batch streaming schedule event trigger window checkpoint Kubeflow DAG "
        "runnable CLI python -m console script web dashboard streamlit run training evaluation scoring output",
        vector_limit=5, graph_limit=1,
    )
    contract_hits = index.retrieve(
        "HTTP response contract awaited synchronous response return result medium confidence review background queued "
        "client polling external dependency endpoint region egress VPC routing deployment configuration",
        vector_limit=4, graph_limit=1,
    )
    architecture_overviews = []
    runtime_hits = []
    pipeline_hits = []
    command_hits = {}
    for document in documents:
        source = document.metadata["source"]
        if document.metadata.get("category") == "docs":
            if PurePosixPath(source).name.lower() in {"architecture.md", "architecture.rst", "architecture.txt"}:
                lines = document.text.splitlines()
                overview = "\n".join(lines[:24])[:1600]
                architecture_overviews.append({
                    "text": overview,
                    "citation": {
                        "source": source, "line_start": 1,
                        "line_end": len(overview.splitlines()), "status": "documented",
                    },
                })
            continue
        lines = document.text.splitlines()
        marker = next((index for index, line in enumerate(lines) if PIPELINE_MARKER.search(line)), None)
        if marker is not None and len(pipeline_hits) < 4:
            first = max(0, marker - 2)
            section = "\n".join(lines[first:marker + 17])[:1600]
            pipeline_hits.append({
                "text": section,
                "citation": {
                    "source": source, "line_start": first + 1,
                    "line_end": first + len(section.splitlines()), "status": "code",
                },
            })
        for line_number, line in enumerate(lines, start=1):
            if line.lstrip().startswith("#"):
                continue
            match = GCLOUD_COMMAND.search(line)
            if match:
                if RUN_DEPLOY.search(line):
                    # Keep only entrypoint flags from the continued command.
                    selected = [line.strip()]
                    end = line_number
                    while end < len(lines) and lines[end - 1].rstrip().endswith("\\"):
                        if RUN_ENTRYPOINT.match(lines[end]):
                            selected.append(lines[end].strip())
                        end += 1
                    if len(selected) > 1:
                        assignments = [
                            (index, value.strip()) for index, value in enumerate(lines[:line_number - 1], start=1)
                            if re.match(r"^\s*(?:export\s+)?SERVICE=", value)
                        ]
                        start = line_number
                        if "${SERVICE}" in line and assignments:
                            start, assignment = assignments[-1]
                            selected.insert(0, assignment)
                        runtime_hits.append({
                            "text": "\n".join(selected),
                            "citation": {"source": source, "line_start": start,
                                         "line_end": end, "status": "scripted"},
                        })
                group = match["group"] or "storage"
                priority = (
                    bool(DEPLOYMENT_ACTION.search(line)),
                    document.metadata.get("category") == "infra",
                )
                if group not in command_hits or priority > command_hits[group][0]:
                    command_hits[group] = (priority, {
                        "text": line.strip(),
                        "citation": {
                            "source": source, "line_start": line_number,
                            "line_end": line_number, "status": "scripted",
                        },
                    })
    commands = sorted(command_hits.values(), key=lambda item: item[0], reverse=True)
    route_hits = python_route_evidence({
        document.metadata["source"]: document.text for document in documents
        if document.metadata.get("category") == "application"
    })
    hits = []
    seen_hits = set()
    for hit in [
        *(hit for _, hit in commands[:5]),
        *architecture_overviews[:2],
        *route_hits,
        *runtime_hits[:4],
        *pipeline_hits,
        *contract_hits[:4],
        *workflow_hits,
        *indexed_hits,
        *architecture_hits,
    ]:
        key = (hit["citation"]["source"], hit["text"])
        if key not in seen_hits:
            seen_hits.add(key)
            hits.append(hit)
    hits = hits[:20 + len(route_hits) + min(4, len(runtime_hits)) + len(pipeline_hits) + min(4, len(contract_hits))]
    excerpts = {}
    for number, hit in enumerate(hits, start=1):
        excerpts[f"W{number}"] = {
            "text": hit["text"][:1600],
            "citation": {
                key: value for key, value in hit["citation"].items()
                if key in {"source", "page", "reference", "line_start", "line_end", "status"}
            },
        }
    prompt = (
        prompt_text("workspace_expert") + "\n"
        + json.dumps({"task_brief": brief.model_dump(), "excerpts": excerpts})
    )
    schema = WorkspaceFindings.model_json_schema()

    def cited_items(result: WorkspaceFindings):
        return [*result.findings, *result.services, *result.connections]

    def usable_connections(result: WorkspaceFindings) -> list[ConnectionFinding]:
        ids = {item.id for item in result.services if set(item.evidence) <= excerpts.keys()}
        return [
            item for item in result.connections
            if item.source in ids and item.target in ids and item.source != item.target
            and set(item.evidence) <= excerpts.keys()
        ]

    correction = ""
    try:
        findings = _read_evidence_reply(WorkspaceFindings, request_json(reason, prompt, schema))
    except ValueError as exc:
        correction = validation_summary(exc)
    if correction:
        try:
            findings = _read_evidence_reply(WorkspaceFindings, request_json(
                reason,
                prompt + "\n" + prompt_text("workspace_citation_retry") + "\n"
                + f"Correct this issue: {correction} Use only these evidence IDs: {', '.join(excerpts)}.",
                schema,
            ))
        except ValueError as exc:
            raise ValueError(f"Workspace expert response could not be validated: {validation_summary(exc)}") from None
    before = len(cited_items(findings))
    findings.findings = [finding for finding in findings.findings if set(finding.evidence) <= excerpts.keys()]
    services = {item.id: item for item in findings.services if set(item.evidence) <= excerpts.keys()}
    findings.services = list(services.values())
    findings.connections = usable_connections(findings)
    if len(cited_items(findings)) != before:
        findings.unknowns = [
            "Some workspace findings were omitted because their citations or connections could not be verified.",
            *findings.unknowns[:3],
        ]
    application_ids = {item.id for item in findings.services if item.layer == "application"}
    if len(services) > 1 and application_ids and not any(
        {item.source, item.target} & application_ids for item in findings.connections
    ):
        try:
            recovery = _read_evidence_reply(WorkspaceConnections, request_json(
                reason, prompt_text("workspace_connections") + "\n" + json.dumps({
                    "services": [item.model_dump() for item in findings.services],
                    "excerpts": excerpts,
                }),
                WorkspaceConnections.model_json_schema(),
            ))
        except ValueError:
            recovery = WorkspaceConnections(connections=[])
        new_stages = {
            item.id: item for item in recovery.stages
            if item.id not in services and item.layer == "application"
            and set(item.evidence) <= excerpts.keys()
        }
        stage_ids = set(list(new_stages)[:max(0, 20 - len(services))])
        available_ids = services.keys() | stage_ids
        existing = {(item.source, item.target, item.operation) for item in findings.connections}
        connected = set()
        for item in recovery.connections:
            if len(findings.connections) >= 26:
                break
            key = (item.source, item.target, item.operation)
            if (
                key not in existing and item.source in available_ids and item.target in available_ids
                and item.source != item.target and set(item.evidence) <= excerpts.keys()
            ):
                findings.connections.append(item)
                existing.add(key)
                connected.update((item.source, item.target))
        findings.services.extend(item for key, item in new_stages.items() if key in stage_ids & connected)
    for item in cited_items(findings):
        item.evidence = list(dict.fromkeys(item.evidence))[:4]
    cited = {source for finding in cited_items(findings) for source in finding.evidence}
    return findings, {
        source: {"citation": excerpt["citation"]}
        for source, excerpt in excerpts.items() if source in cited
    }
