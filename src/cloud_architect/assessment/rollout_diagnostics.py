"""Investigate a bounded Google Cloud rollout and return cited findings."""

import json
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, model_validator

from .prompts import prompt_text
from .vertex import request_json

Identifier = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,99}$")]
BriefText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)]


class ObservationWindow(BaseModel):
    start: datetime
    end: datetime

    @model_validator(mode="after")
    def check_window(self):
        if self.start.utcoffset() is None or self.end.utcoffset() is None:
            raise ValueError("Specify a time zone for both rollout timestamps.")
        if not timedelta(0) < self.end - self.start <= timedelta(hours=24):
            raise ValueError("The rollout window must be positive and at most 24 hours.")
        return self


class RolloutScope(ObservationWindow):
    project: Identifier
    region: Identifier
    service: Identifier
    revision: Identifier


ResourceType = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_./-]{0,180}$")]
LabelName = Annotated[str, StringConstraints(pattern=r"^[a-z_][a-z0-9_]{0,63}$")]
LabelValue = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.:/-]{0,199}$")]


class ObservedResource(BaseModel):
    project: Identifier
    resource_type: ResourceType
    labels: dict[LabelName, LabelValue] = Field(min_length=1, max_length=8)
    metric: ResourceType | None = None
    monitoring_resource_type: ResourceType | None = None
    monitoring_labels: dict[LabelName, LabelValue] | None = Field(
        default=None, min_length=1, max_length=8,
    )


class MultiResourceRollout(ObservationWindow):
    target: ObservedResource
    dependencies: list[ObservedResource] = Field(default_factory=list, max_length=3)


DiagnosticScope = RolloutScope | MultiResourceRollout


class DiagnosticFinding(BaseModel):
    observation: BriefText
    evidence: list[str] = Field(min_length=1, max_length=4)


class Diagnosis(BaseModel):
    findings: list[DiagnosticFinding] = Field(max_length=5)
    likely_cause: BriefText | None
    next_check: BriefText
    follow_up: Literal["recent_logs", "none"]


class CloudRunDiagnosticsTools:
    """Cloud Run readiness plus scoped Logging and Monitoring reads."""

    def __init__(self, request: Callable[..., dict]) -> None:
        self.request = request

    def readiness(self, scope: RolloutScope) -> dict:
        path = (
            f"projects/{scope.project}/locations/{scope.region}/services/{scope.service}"
            f"/revisions/{scope.revision}"
        )
        data = self.request("GET", f"https://run.googleapis.com/v2/{path}")
        return {
            "revision": path,
            "conditions": [
                {key: str(item[key])[:500] for key in ("type", "state", "reason", "message") if key in item}
                for item in data.get("conditions", [])[:10]
            ],
        }

    @staticmethod
    def _labels(scope: RolloutScope) -> str:
        return " AND ".join((
            'resource.type="cloud_run_revision"',
            f'resource.labels.project_id="{scope.project}"',
            f'resource.labels.location="{scope.region}"',
            f'resource.labels.service_name="{scope.service}"',
            f'resource.labels.revision_name="{scope.revision}"',
        ))

    def logs(self, scope: RolloutScope, *, warnings_only: bool = True) -> dict:
        return self.read_logs(scope.project, self._labels(scope), scope, warnings_only=warnings_only)

    def read_logs(
        self, project: str, selector: str, scope: ObservationWindow, *, warnings_only: bool = True,
    ) -> dict:
        query = (
            f'{selector} AND timestamp >= "{scope.start.isoformat()}"'
            f' AND timestamp <= "{scope.end.isoformat()}"'
        )
        if warnings_only:
            query += " AND severity>=WARNING"
        data = self.request("POST", "https://logging.googleapis.com/v2/entries:list", json={
            "resourceNames": [f"projects/{project}"],
            "filter": query,
            "pageSize": 12,
            "orderBy": "timestamp desc",
        })
        entries = []
        for item in data.get("entries", [])[:12]:
            payload = item.get("jsonPayload")
            message = (payload.get("message") if isinstance(payload, dict) else None) or item.get("textPayload")
            entries.append({
                "timestamp": item.get("timestamp"),
                "insert_id": item.get("insertId"),
                "log_name": item.get("logName"),
                "severity": item.get("severity"),
                "message": str(message or "")[:500],
            })
        return {"entries": entries, "more_entries": bool(data.get("nextPageToken"))}

    def request_metrics(self, scope: RolloutScope) -> dict:
        metric = "run.googleapis.com/request_count"
        data = self.read_metric(scope.project, self._labels(scope), metric, scope)
        counts: dict[str, int] = {}
        for series in data.get("timeSeries", []):
            code = series.get("metric", {}).get("labels", {}).get("response_code_class", "unknown")
            values = [int(point["value"]["int64Value"]) for point in series.get("points", [])]
            if values:
                counts[code] = counts.get(code, 0) + sum(values)
        return {
            "metric": metric, "unit": "requests", "counts_by_response_class": counts,
            "partial": bool(data.get("nextPageToken") or data.get("executionErrors")),
        }

    def read_metric(self, project: str, selector: str, metric: str, scope: ObservationWindow) -> dict:
        return self.request(
            "GET", f"https://monitoring.googleapis.com/v3/projects/{project}/timeSeries",
            params={
                "filter": f'metric.type="{metric}" AND {selector}',
                "interval.startTime": scope.start.isoformat(),
                "interval.endTime": scope.end.isoformat(),
                "pageSize": 100,
                "view": "FULL",
            },
        )


def resource_selector(resource: ObservedResource, *, monitoring: bool = False) -> str:
    resource_type = resource.monitoring_resource_type if monitoring else None
    labels = resource.monitoring_labels if monitoring else None
    return " AND ".join((
        f'resource.type="{resource_type or resource.resource_type}"',
        *(f'resource.labels.{name}="{value}"' for name, value in (labels or resource.labels).items()),
    ))


def diagnose_rollout(
    scope: DiagnosticScope,
    question: str,
    *,
    tools: CloudRunDiagnosticsTools,
    reason: Callable[[str], str],
) -> dict:
    """Collect evidence and allow one model-directed follow-up log read."""
    evidence = {}
    gaps = []

    def collect(key: str, source: str, read: Callable[[], dict]) -> None:
        try:
            evidence[key] = {"source": source, "data": read()}
        except RuntimeError as exc:
            gaps.append(f"{source}: {exc}")

    def analyze(allow_follow_up: bool) -> Diagnosis:
        draft = request_json(
            reason,
            prompt_text("rollout_diagnostics") + "\n"
            + json.dumps({
                "question": question, "scope": scope.model_dump(mode="json"),
                "evidence": evidence, "gaps": gaps, "allow_follow_up": allow_follow_up,
            }),
            Diagnosis.model_json_schema(),
        )
        diagnosis = Diagnosis.model_validate_json(draft)
        if any(set(finding.evidence) - evidence.keys() for finding in diagnosis.findings):
            raise ValueError("Diagnostics cited evidence that was not collected.")
        if diagnosis.likely_cause and not diagnosis.findings:
            raise ValueError("A likely cause requires cited diagnostic findings.")
        return diagnosis

    if isinstance(scope, RolloutScope):
        collect("T1", "Cloud Run revision status", lambda: tools.readiness(scope))
        collect("T2", "Cloud Logging warnings and errors", lambda: tools.logs(scope))
        collect("T3", "Cloud Monitoring request counts", lambda: tools.request_metrics(scope))
    else:
        gaps.append("Service-specific readiness was not checked for this target.")
        def collect_resource(number: int, resource: ObservedResource) -> None:
            selector = resource_selector(resource)
            label = f"{resource.project}: {selector}"
            collect(f"T{number}L", f"Cloud Logging for {label}", lambda: tools.read_logs(
                resource.project, selector, scope,
            ))
            if resource.metric:
                metric_selector = resource_selector(resource, monitoring=True)

                def metric_samples() -> dict:
                    data = tools.read_metric(resource.project, metric_selector, resource.metric, scope)
                    series = data.get("timeSeries", [])
                    return {
                        "metric": resource.metric,
                        "series": [
                            {
                                "labels": item.get("metric", {}).get("labels", {}),
                                "unit": item.get("unit"),
                                "points": [
                                    {"interval": point.get("interval"), "value": {
                                        key: value for key, value in point.get("value", {}).items()
                                        if key in {"doubleValue", "int64Value", "boolValue"}
                                    }}
                                    for point in item.get("points", [])[:6]
                                ],
                            }
                            for item in series[:4]
                        ],
                        "sampling": "Up to 4 series and 6 points per series; not a window aggregate.",
                        "partial": bool(data.get("nextPageToken") or data.get("executionErrors")),
                    }

                collect(f"T{number}M", f"Cloud Monitoring {resource.metric} for {label}", metric_samples)

        for number, resource in enumerate([scope.target, *scope.dependencies], start=1):
            collect_resource(number, resource)
    diagnosis = analyze(True)
    if diagnosis.follow_up == "recent_logs":
        if isinstance(scope, RolloutScope):
            collect("T4", "Cloud Logging recent entries", lambda: tools.logs(scope, warnings_only=False))
        else:
            collect("TF", f"Cloud Logging recent entries for {scope.target.project}: "
                    f"{resource_selector(scope.target)}", lambda: tools.read_logs(
                        scope.target.project, resource_selector(scope.target), scope, warnings_only=False,
                    ))
        diagnosis = analyze(False)
    return {
        "scope": scope.model_dump(mode="json"),
        **diagnosis.model_dump(exclude={"follow_up"}),
        "sources": {
            key: {
                "source": record["source"],
                "log_references": [
                    {field: entry[field] for field in ("log_name", "timestamp", "insert_id")}
                    for entry in record["data"].get("entries", [])
                ],
            }
            for key, record in evidence.items()
        },
        "gaps": gaps,
    }
