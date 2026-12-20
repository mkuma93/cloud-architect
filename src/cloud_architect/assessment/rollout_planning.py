"""Resolve deployment resource names into read-only diagnostics scopes."""

import re
from typing import Annotated

from pydantic import Field, StringConstraints

from .rollout_diagnostics import (
    MultiResourceRollout,
    ObservationWindow,
    ObservedResource,
)

ResourceName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
PART = r"([a-zA-Z0-9_-]+)"


class DeploymentRecord(ObservationWindow):
    target_resource: ResourceName
    observed_target_resource: ResourceName | None = None
    dependency_resources: list[ResourceName] = Field(default_factory=list, max_length=3)


def resolve_resource(name: str) -> tuple[ObservedResource, str]:
    match = re.fullmatch(rf"projects/{PART}/locations/{PART}/services/{PART}/revisions/{PART}", name)
    if match:
        project, region, service, revision = match.groups()
        return ObservedResource(
            project=project, resource_type="cloud_run_revision",
            labels={"project_id": project, "location": region, "service_name": service, "revision_name": revision},
            metric="run.googleapis.com/request_count",
        ), "Cloud Run revision readiness startup logs request metrics"
    match = re.fullmatch(rf"apps/{PART}/services/{PART}/versions/{PART}", name)
    if match:
        project, service, version = match.groups()
        return ObservedResource(
            project=project, resource_type="gae_app",
            labels={"project_id": project, "module_id": service, "version_id": version},
        ), "App Engine version serving status application logs troubleshooting"
    match = re.fullmatch(rf"projects/{PART}/locations/{PART}/endpoints/{PART}", name)
    if match:
        project, region, endpoint = match.groups()
        return ObservedResource(
            project=project, resource_type="aiplatform.googleapis.com/Endpoint",
            labels={"location": region, "endpoint_id": endpoint},
        ), "Vertex AI endpoint model deployment prediction logs troubleshooting"
    match = re.fullmatch(rf"projects/{PART}/instances/{PART}", name)
    if match:
        project, instance = match.groups()
        return ObservedResource(
            project=project, resource_type="cloudsql_database",
            labels={"project_id": project, "database_id": f"{project}:{instance}"},
            metric="cloudsql.googleapis.com/database/cpu/utilization",
        ), "Cloud SQL instance connection errors database logs monitoring"
    match = re.fullmatch(rf"projects/{PART}/datasets/{PART}", name)
    if match:
        project, dataset = match.groups()
        return ObservedResource(
            project=project, resource_type="bigquery_dataset",
            labels={"project_id": project, "dataset_id": dataset},
        ), "BigQuery dataset audit logs failed jobs troubleshooting"
    raise ValueError("Unsupported deployment resource name. Supply an explicit monitored resource scope.")


def resolve_deployment(record: DeploymentRecord) -> tuple[MultiResourceRollout, list[str]]:
    target, topic = resolve_resource(record.observed_target_resource or record.target_resource)
    dependencies = []
    topics = [topic]
    for name in dict.fromkeys(record.dependency_resources):
        resource, dependency_topic = resolve_resource(name)
        if resource != target:
            dependencies.append(resource)
            topics.append(dependency_topic)
    return MultiResourceRollout(
        start=record.start, end=record.end, target=target, dependencies=dependencies,
    ), list(dict.fromkeys(topics))
