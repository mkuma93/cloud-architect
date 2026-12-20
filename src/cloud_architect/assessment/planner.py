"""Plan and coordinate the assessment's specialist handoffs."""

import json
from collections.abc import Callable

from langgraph.graph import END, START, StateGraph
from pydantic import Field

from ..services.workspace import WorkspaceSession
from .prompts import prompt_text
from .validation import validation_summary
from .vertex import request_json
from .workspace_expert import FindingText, WorkspaceTaskBrief


class AssessmentPlan(WorkspaceTaskBrief):
    documentation_topics: list[FindingText] = Field(default_factory=list, max_length=5)
    decision_criteria: list[FindingText] = Field(default_factory=list, max_length=6)
    diagnostic_focus: FindingText | None = None


def review_workspace_evidence(state: dict) -> dict:
    """Carry unresolved workspace questions into the remaining handoffs."""
    findings = state["workspace_findings"]
    follow_up = list(findings.unknowns)
    if len(findings.services) > 1 and not findings.connections:
        follow_up.append(
            "Which source or live check can establish the missing connections between the identified components?"
        )
    if not findings.findings and state["workspace"].greenfield:
        follow_up.append(
            "Which workload assumptions must be confirmed before choosing and provisioning the first deployment?"
        )
    return {"planner_follow_up": list(dict.fromkeys(follow_up))}


def plan_assessment(
    reason: Callable[[str], str], workspace: WorkspaceSession, question: str,
    public_topics: list[str], *, diagnostics_available: bool,
    user_inputs: list[str] | None = None,
) -> AssessmentPlan:
    context = {
        "goal": workspace.goal,
        "question": question,
        "constraints": workspace.constraints,
        "greenfield": workspace.greenfield,
        "has_workspace": workspace.root is not None,
        "diagnostics_available": diagnostics_available,
        "allowed_documentation_topics": public_topics,
        "user_reported_inputs": user_inputs or [],
    }
    prompt = prompt_text("orchestrator_plan") + "\n" + json.dumps(context)
    try:
        plan = AssessmentPlan.model_validate_json(request_json(
            reason, prompt, AssessmentPlan.model_json_schema(), fast=True,
        ))
    except ValueError as exc:
        correction = f"Return a corrected assessment plan. Validation issue: {validation_summary(exc)}"
        try:
            plan = AssessmentPlan.model_validate_json(request_json(
                reason, f"{prompt}\n{correction}", AssessmentPlan.model_json_schema(),
            ))
        except ValueError as error:
            raise ValueError(f"The planner could not produce a valid assessment plan. {validation_summary(error)}") from None
    plan.documentation_topics = [
        topic for topic in dict.fromkeys(plan.documentation_topics) if topic in public_topics
    ]
    if not diagnostics_available:
        plan.diagnostic_focus = None
    return plan


def build_planner_workflow(
    state_schema, *, plan, inspect_workspace, search_docs, diagnose, assess, validate,
):
    graph = StateGraph(state_schema)
    graph.add_node("plan_assessment", plan)
    graph.add_node("retrieve_workspace", inspect_workspace)
    graph.add_node("review_workspace_evidence", review_workspace_evidence)
    graph.add_node("retrieve_documentation", search_docs)
    graph.add_node("investigate_rollout", diagnose)
    graph.add_node("write_assessment", assess)
    graph.add_node("validate_assessment", validate)
    graph.add_edge(START, "plan_assessment")
    graph.add_edge("plan_assessment", "retrieve_workspace")
    graph.add_edge("retrieve_workspace", "review_workspace_evidence")
    graph.add_edge("review_workspace_evidence", "retrieve_documentation")
    graph.add_conditional_edges(
        "retrieve_documentation",
        lambda state: "diagnose" if "rollout" in state or "deployment" in state else "assess",
        {"diagnose": "investigate_rollout", "assess": "write_assessment"},
    )
    graph.add_edge("investigate_rollout", "write_assessment")
    graph.add_edge("write_assessment", "validate_assessment")
    graph.add_edge("validate_assessment", END)
    return graph.compile()
