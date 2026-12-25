"""Summarize the operations recorded by Terraform in an operator-supplied plan."""

import json
from pathlib import Path


def review_baseline_plan(path: Path) -> dict:
    with path.open("rb") as handle:
        raw = handle.read(16 * 1024 * 1024 + 1)
    if len(raw) > 16 * 1024 * 1024:
        raise ValueError("The Terraform plan JSON exceeds the 16 MiB review limit.")
    plan = json.loads(raw)
    if not isinstance(plan, dict) or not str(plan.get("format_version", "")).startswith("1."):
        raise ValueError("Provide JSON exported by terraform show -json from the reviewed saved plan.")
    if plan.get("errored") or plan.get("complete") is not True or plan.get("deferred_changes"):
        return {"status": "incomplete", "imports": [], "changes": []}
    imports, changes = [], []
    resources = plan.get("resource_changes", [])
    if not isinstance(resources, list):
        raise ValueError("Terraform returned an invalid resource change list.")
    for resource in resources:
        change = resource["change"]
        address = resource["address"]
        actions = change["actions"]
        if resource.get("previous_address") or actions not in (["no-op"], ["read"]):
            changes.append({"address": address, "actions": actions, "moved": bool(resource.get("previous_address"))})
        if change.get("importing") is not None:
            imports.append({"address": address, "type": resource.get("type")})
    return {
        "status": "changes_detected" if changes else "import_only" if imports else "no_resource_changes",
        "imports": imports,
        "changes": changes,
        "scope_limit": "This checks recorded resource operations. Confirm import targets and existing state ownership separately.",
    }
