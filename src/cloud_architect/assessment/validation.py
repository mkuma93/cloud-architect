"""Validate the structure and evidence references of a proposed architecture."""

import json
import re
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]

# These checks describe assessment fields, not deployment API requirements.
SERVICE_SETTINGS = {
    "bigquery.dataset": ("location", "retention"),
    "bigquery.table": ("partitioning",),
    "bigquery.workload": ("query_cost_control",),
    "bigtable.instance": ("row_key_design",),
    "bigtable.cluster": ("location", "scaling"),
    "cloud_run.service": ("region", "max_instances"),
    "cloud_sql.instance": ("region", "engine", "storage"),
    "app_engine.service": ("environment", "runtime", "scaling"),
    "firestore.database": ("location", "mode"),
    "firebase_authentication.project": ("sign_in_providers",),
    "cloud_armor.rate_limit": ("threshold", "interval", "key"),
    "pubsub.subscription": ("delivery_mode",),
}
NUMERIC_SETTINGS = {
    "cloud_run.service": {"max_instances": "instances"},
    "cloud_sql.instance": {"storage": "GiB"},
    "cloud_armor.rate_limit": {"threshold": "requests", "interval": "seconds"},
}


class Setting(BaseModel):
    value: Text | int | float | bool | None = None
    unit: Text | None = None
    rationale: Text


class Resource(BaseModel):
    id: Text
    resource_type: Text
    purpose: Text
    settings: dict[Text, Setting]
    depends_on: list[Text]
    dependency_operations: dict[Text, Text] = Field(default_factory=dict)
    dependency_evidence: dict[Text, list[Text]] = Field(default_factory=dict)
    application_placement: dict[Text, list[Text]] = Field(default_factory=dict)
    evidence: list[Text]
    evidence_unverified: bool = False


class AssessmentInputRequest(BaseModel):
    question: Text
    why_it_matters: Text
    blocks_assessment: bool = False
    request_type: Literal["clarification", "risk_permission"] = "clarification"
    answer_examples: list[Text] = Field(default_factory=list, max_length=3)


class DeploymentVerificationCheck(BaseModel):
    requirement: Text
    proposed_baseline: Text
    verification_method: Text
    success_criterion: Text
    evidence: list[Text]
    input_request: AssessmentInputRequest | None = None


class DeploymentTarget(BaseModel):
    resource_id: Text
    rationale: Text
    unresolved_requirements: list[Text]
    verification_checks: list[DeploymentVerificationCheck] = Field(default_factory=list, max_length=6)


ServiceName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9.-]{0,90}\.googleapis\.com$")]


class AccessRequirement(BaseModel):
    kind: Literal["api", "iam", "network"]
    resource: Text
    identity: Text
    access_needed: Text
    rationale: Text
    evidence: list[Text]
    api_service: ServiceName | None = None
    iam_role: Text | None = None
    iam_member: Text | None = None
    iam_scope: Literal["project", "resource", "unknown"] = "unknown"
    evidence_unverified: bool = False

    @model_validator(mode="after")
    def check_service_name(self):
        if (self.kind == "api") != (self.api_service is not None):
            raise ValueError("Supply api_service for API requirements only.")
        return self


class ArchitectureAlternative(BaseModel):
    option: Text
    trade_off: Text
    reason_not_selected: Text
    evidence: list[Text]


class FrameworkReview(BaseModel):
    pillar: Literal["operations", "security", "reliability", "cost", "performance", "sustainability"]
    assessment: Text
    verification_needed: Text
    evidence: list[Text]


class Improvement(BaseModel):
    title: Text
    priority: Literal["high", "medium", "low"]
    affected_resources: list[Text]
    current_state: Text
    proposed_change: Text
    expected_benefit: Text
    success_check: Text
    evidence: list[Text]


class ProcessingRecommendation(BaseModel):
    stage: Text
    mode: Literal["batch", "event_triggered_batch", "streaming", "synchronous", "undetermined"]
    trigger: Text
    rationale: Text
    alternative: Text
    validation_check: Text
    evidence: list[Text]


class ArchitectureDecision(BaseModel):
    recommendation: Text
    decisive_tradeoff: Text
    rollout_readiness: Literal["design_review", "verification_needed", "blocked", "rollout_review"]
    readiness_reason: Text
    next_action: Text
    evidence: list[Text]


class AssessmentReport(BaseModel):
    summary: Text
    architecture_decision: ArchitectureDecision | None = None
    input_request: AssessmentInputRequest | None = None
    resources: list[Resource] = Field(min_length=1)
    assumptions: list[Text]
    verification_steps: list[Text] = Field(min_length=1)
    evidence_gaps: list[Text]
    recommended_deployment_target: DeploymentTarget | None = None
    access_requirements: list[AccessRequirement] = Field(default_factory=list, max_length=15)
    alternatives: list[ArchitectureAlternative] = Field(default_factory=list, max_length=4)
    framework_review: list[FrameworkReview] = Field(default_factory=list, max_length=6)
    improvement_plan: list[Improvement] = Field(default_factory=list, max_length=6)
    processing_recommendations: list[ProcessingRecommendation] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def check_resources(self):
        ids = {resource.id for resource in self.resources}
        if len({item.pillar for item in self.framework_review}) != len(self.framework_review):
            raise ValueError("Each framework pillar may be reviewed only once.")
        if len(ids) != len(self.resources):
            raise ValueError("Resource IDs must be unique.")
        if self.recommended_deployment_target and self.recommended_deployment_target.resource_id not in ids:
            raise ValueError("The recommended deployment target must reference a proposed resource.")
        if any(set(item.affected_resources) - ids for item in self.improvement_plan):
            raise ValueError("An improvement references a resource that was not proposed.")
        for resource in self.resources:
            if resource.id in resource.depends_on or set(resource.depends_on) - ids:
                raise ValueError(f"{resource.id} has an invalid dependency reference.")
            if set(resource.dependency_operations) - set(resource.depends_on):
                raise ValueError(f"{resource.id} labels a dependency it does not reference.")
            if set(resource.dependency_evidence) - set(resource.depends_on):
                raise ValueError(f"{resource.id} cites evidence for a dependency it does not reference.")
            kind = resource.resource_type.lower()
            missing = set(SERVICE_SETTINGS.get(kind, ())) - resource.settings.keys()
            if missing:
                raise ValueError(f"{resource.id} is missing settings: {', '.join(sorted(missing))}.")
            for name, unit in NUMERIC_SETTINGS.get(kind, {}).items():
                setting = resource.settings[name]
                value = setting.value
                if value is not None and (type(value) is not int or value <= 0 or setting.unit != unit):
                    raise ValueError(f"{resource.id}.{name} must be a positive integer in {unit}.")
        return self


def validate_assessment(
    raw: str, source_ids: set[str], *, application_ids: set[str] | None = None,
) -> AssessmentReport:
    report = AssessmentReport.model_validate_json(raw)
    for resource in report.resources:
        if set(resource.evidence) - source_ids:
            raise ValueError(f"{resource.id} cites evidence that was not retrieved.")
        if any(set(citations) - source_ids for citations in resource.dependency_evidence.values()):
            raise ValueError(f"{resource.id} cites dependency evidence that was not retrieved.")
        if application_ids is not None and set(resource.application_placement) - application_ids:
            raise ValueError(f"{resource.id} places an unknown application component.")
        if any(set(citations) - source_ids for citations in resource.application_placement.values()):
            raise ValueError(f"{resource.id} cites placement evidence that was not retrieved.")
    for requirement in report.access_requirements:
        if set(requirement.evidence) - source_ids:
            name = requirement.api_service or requirement.iam_role or requirement.resource
            raise ValueError(f"Access for {name} ({requirement.identity}) cites evidence that was not retrieved.")
    if report.architecture_decision and set(report.architecture_decision.evidence) - source_ids:
        raise ValueError("The architecture decision cites evidence that was not retrieved.")
    if report.recommended_deployment_target and any(
        set(check.evidence) - source_ids for check in report.recommended_deployment_target.verification_checks
    ):
        raise ValueError("A deployment verification check cites evidence that was not retrieved.")
    if any(set(item.evidence) - source_ids for item in [
        *report.alternatives, *report.framework_review, *report.improvement_plan,
        *report.processing_recommendations,
    ]):
        raise ValueError("An architecture review item cites evidence that was not retrieved.")
    return report


def normalize_citation_fields(value):
    """Repair citation formatting without guessing what a reference meant."""
    if isinstance(value, list):
        return [normalize_citation_fields(item) for item in value]
    if not isinstance(value, dict):
        return value

    def citations(raw):
        items = raw if isinstance(raw, list) else [raw]
        result = []
        for item in items:
            text = item.strip().strip("[]()").strip().upper() if isinstance(item, str) else ""
            if re.fullmatch(r"[A-Z]\d+(?:\s*,\s*[A-Z]\d+)*", text):
                result.extend(part.strip() for part in text.split(","))
            else:
                result.append(text or "INVALID_REFERENCE")
        return list(dict.fromkeys(result))

    normalized = {}
    for key, item in value.items():
        if key == "evidence":
            normalized[key] = citations(item)
        elif key in {"dependency_evidence", "application_placement"} and isinstance(item, dict):
            normalized[key] = {name: citations(ids) for name, ids in item.items()}
        elif key == "settings":
            normalized[key] = item
        else:
            normalized[key] = normalize_citation_fields(item)
    return normalized


INLINE_CITATIONS = re.compile(r"\[\s*([A-Za-z]\d+(?:\s*,\s*[A-Za-z]\d+)*)\s*\]")
PROSE_FIELDS = {
    "summary", "recommendation", "decisive_tradeoff", "readiness_reason", "next_action",
    "assumptions", "verification_steps", "evidence_gaps", "unresolved_requirements",
    "purpose", "rationale", "requirement", "proposed_baseline", "verification_method",
    "success_criterion", "question", "why_it_matters", "answer_examples", "access_needed",
    "option", "trade_off", "reason_not_selected", "assessment", "verification_needed",
    "title", "current_state", "proposed_change", "expected_benefit", "success_check",
    "stage", "trigger", "alternative", "validation_check",
}


def _clean_inline_citations(value, source_ids: set[str], *, prose: bool = False, removed: set[str]):
    if isinstance(value, list):
        return [_clean_inline_citations(item, source_ids, prose=prose, removed=removed) for item in value]
    if isinstance(value, dict):
        return {
            key: _clean_inline_citations(item, source_ids, prose=key in PROSE_FIELDS, removed=removed)
            for key, item in value.items()
        }
    if not prose or not isinstance(value, str):
        return value

    def replace(match: re.Match) -> str:
        ids = [part.strip().upper() for part in match[1].split(",")]
        verified = list(dict.fromkeys(source for source in ids if source in source_ids))
        removed.update(set(ids) - source_ids)
        return f"[{', '.join(verified)}]" if verified else ""

    return INLINE_CITATIONS.sub(replace, value).strip() or "Evidence unavailable."


def reconcile_assessment_citations(
    raw: str, source_ids: set[str], *, application_ids: set[str] | None = None,
) -> str:
    """Conserve evidenced content and make unsupported proposals explicit."""
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        # Preserve Pydantic's location and error format for bounded structural correction.
        return AssessmentReport.model_validate_json(raw).model_dump_json()
    if isinstance(payload, dict):
        for field in ("resources", "access_requirements", "alternatives", "framework_review",
                      "improvement_plan", "processing_recommendations"):
            items = payload.get(field)
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict):
                        item.setdefault("evidence", ["INVALID_REFERENCE"])
        if isinstance(decision := payload.get("architecture_decision"), dict):
            decision.setdefault("evidence", ["INVALID_REFERENCE"])
        if isinstance(target := payload.get("recommended_deployment_target"), dict):
            checks = target.get("verification_checks")
            if isinstance(checks, list):
                for item in checks:
                    if isinstance(item, dict):
                        item.setdefault("evidence", ["INVALID_REFERENCE"])
    report = AssessmentReport.model_validate(normalize_citation_fields(payload))
    for resource in report.resources:
        if set(resource.evidence) - source_ids:
            resource.evidence = [source for source in resource.evidence if source in source_ids]
            resource.evidence_unverified = True
            report.evidence_gaps.append(f"Some cited support for proposed resource {resource.id} could not be verified.")
        for dependency, sources in list(resource.dependency_evidence.items()):
            if set(sources) <= source_ids:
                continue
            verified = [source for source in sources if source in source_ids]
            if verified:
                resource.dependency_evidence[dependency] = verified
            else:
                del resource.dependency_evidence[dependency]
                resource.dependency_operations.pop(dependency, None)
                resource.depends_on = [name for name in resource.depends_on if name != dependency]
            report.evidence_gaps.append(
                f"Some cited support for the proposed connection from {resource.id} to {dependency} could not be verified."
            )
        for component, sources in list(resource.application_placement.items()):
            if application_ids is not None and component not in application_ids:
                del resource.application_placement[component]
                report.evidence_gaps.append(
                    f"Proposed placement on {resource.id} referenced an application component absent from the workspace inventory."
                )
                continue
            if set(sources) <= source_ids:
                continue
            verified = [source for source in sources if source in source_ids]
            if verified:
                resource.application_placement[component] = verified
            else:
                del resource.application_placement[component]
            report.evidence_gaps.append(
                f"Some cited support for placing application component {component} on {resource.id} could not be verified."
            )
    for requirement in report.access_requirements:
        if set(requirement.evidence) - source_ids:
            requirement.evidence = [source for source in requirement.evidence if source in source_ids]
            requirement.evidence_unverified = True
            name = requirement.api_service or requirement.iam_role or requirement.resource
            report.evidence_gaps.append(
                f"Confirm whether {requirement.identity} needs {name} for {requirement.resource}. "
                "The access proposal included a source that could not be verified."
            )
    removed = []
    groups = (
        ("alternatives", "architecture alternatives"),
        ("framework_review", "Well-Architected review items"),
        ("improvement_plan", "improvements"),
        ("processing_recommendations", "processing recommendations"),
    )
    for field, label in groups:
        items = getattr(report, field)
        retained = [item for item in items if set(item.evidence) <= source_ids]
        if len(retained) != len(items):
            setattr(report, field, retained)
            removed.append(label)
    if target := report.recommended_deployment_target:
        checks = [item for item in target.verification_checks if set(item.evidence) <= source_ids]
        if len(checks) != len(target.verification_checks):
            target.verification_checks = checks
            removed.append("deployment verification checks")
    if report.architecture_decision and set(report.architecture_decision.evidence) - source_ids:
        decision = report.architecture_decision
        decision.evidence = [source for source in decision.evidence if source in source_ids]
        decision.rollout_readiness = "verification_needed"
        decision.readiness_reason = (
            "Some evidence cited for this recommendation could not be verified. "
            "Review the evidence gaps before treating the recommendation as ready for rollout."
        )
        report.evidence_gaps.append("The architecture recommendation is conditional because some citations could not be verified.")
    if (
        report.architecture_decision and report.architecture_decision.rollout_readiness == "rollout_review"
        and report.recommended_deployment_target
        and any(
            resource.id == report.recommended_deployment_target.resource_id and resource.evidence_unverified
            for resource in report.resources
        )
    ):
        report.architecture_decision.rollout_readiness = "verification_needed"
        report.architecture_decision.readiness_reason = "Verify the missing evidence for the deployment target before rollout review."
    if removed:
        report.evidence_gaps.append(
            "Omitted unsupported review content after citation validation: " + ", ".join(removed) + "."
        )
    discarded_markers: set[str] = set()
    cleaned = _clean_inline_citations(report.model_dump(), source_ids, removed=discarded_markers)
    if discarded_markers:
        cleaned["evidence_gaps"].append(
            "Removed citation markers that did not correspond to retrieved evidence: "
            + ", ".join(sorted(discarded_markers)) + "."
        )
    return json.dumps(cleaned)


def validation_summary(error: ValueError) -> str:
    """Return correction details without including the raw model response."""
    if isinstance(error, ValidationError):
        details = []
        for issue in error.errors(include_input=False, include_context=False, include_url=False)[:6]:
            path = ".".join(map(str, issue["loc"])) or "assessment"
            details.append(f"{path}: {issue['msg']}"[:300])
        return "; ".join(details)
    return str(error)[:500]
