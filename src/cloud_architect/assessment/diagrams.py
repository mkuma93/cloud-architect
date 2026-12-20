"""Build Graphviz diagrams from observed targets and proposed resources."""

import json

DIAGRAM_TITLES = {
    "current": "Current deployment topology",
    "proposed": "Proposed deployment topology",
    "workflow": "Application flow",
    "proposed_workflow": "Application flow with proposed hosting",
}


def _diagram(nodes: list[tuple[str, str]], edges: list[tuple[str, str, str]]) -> str | None:
    if not nodes:
        return None
    identifiers = {key: f"n{number}" for number, (key, _) in enumerate(nodes)}
    lines = [
        "digraph {", "rankdir=TB;",
        'node [shape=box, style=rounded, fontname="Helvetica"];',
        'edge [fontname="Helvetica", fontsize=10];',
    ]
    for key, label in nodes:
        lines.append(f"{identifiers[key]} [label={json.dumps(label, ensure_ascii=False)}];")
    for source, target, operation in edges:
        if source in identifiers and target in identifiers:
            label = json.dumps(operation, ensure_ascii=False)
            lines.append(f"{identifiers[source]} -> {identifiers[target]} [label={label}];")
    return "\n".join([*lines, "}"])


def build_architecture_diagrams(report: dict) -> dict[str, str | None]:
    """Render topology and workflow views from the same cited architecture model."""
    return {
        name: _diagram(nodes, edges)
        for name, (nodes, edges) in _architecture_views(report).items()
    }


def build_archify_specs(report: dict) -> dict[str, dict]:
    """Translate the same architecture views into Archify's structured input."""
    specs = {}
    for name, (nodes, edges) in _architecture_views(report).items():
        if not nodes:
            continue
        ids = {key: f"node-{index}" for index, (key, _) in enumerate(nodes)}
        edges = [(source, target, label) for source, target, label in edges if source in ids and target in ids]
        # Group dependencies by depth so connected services have room for labels and branches.
        parents = {key: set() for key in ids}
        for source, target, _ in edges:
            parents[target].add(source)
        rows = []
        pending = dict(parents)
        while pending:
            row = [key for key, upstream in pending.items() if not upstream]
            if not row:
                row = [next(iter(pending))]
            rows.append(row)
            for key in row:
                del pending[key]
            for upstream in pending.values():
                upstream.difference_update(row)
        labels = {key: label.split("\n", 1) for key, label in nodes}
        width = max(310, max(len(label.replace("\n", " · ")) for _, label in nodes) * 4 + 25)
        stride = width + 125
        columns = max(map(len, rows))
        components = []
        levels = {}
        positions = {}
        for row_index, row in enumerate(rows):
            for col, key in enumerate(row):
                title, *detail = labels[key]
                levels[key] = row_index
                positions[key] = (40 + (col + (columns - len(row)) / 2) * stride, 70 + row_index * 290)
                components.append({
                    "id": ids[key],
                    "type": "backend" if name in {"workflow", "proposed_workflow"} else "cloud",
                    "label": title,
                    "sublabel": " · ".join(detail).replace("\n", " · "),
                    "pos": list(positions[key]),
                    "size": [width, 100],
                })
        connections = []
        bypass_count = 0
        for index, (source, target, label) in enumerate(edges):
            connection = {
                "id": f"edge-{index}", "from": ids[source], "to": ids[target], "label": label.replace("\n", " · "),
            }
            if levels[source] < levels[target]:
                connection.update(fromSide="bottom", toSide="top")
                source_x, source_y = positions[source]
                target_x, target_y = positions[target]
                if levels[target] - levels[source] == 1:
                    connection["labelAt"] = [(source_x + target_x + width) / 2, (source_y + 100 + target_y) / 2]
                else:
                    lane = 40 + columns * stride + 70 * bypass_count
                    bypass_count += 1
                    source_center, target_center = source_x + width / 2, target_x + width / 2
                    departure, arrival = source_y + 155, target_y - 55
                    connection["via"] = [
                        [source_center, departure], [lane, departure],
                        [lane, arrival], [target_center, arrival],
                    ]
                    connection["labelAt"] = [lane, (departure + arrival) / 2]
            connections.append(connection)
        specs[name] = {
            "schema_version": 1,
            "diagram_type": "architecture",
            "meta": {"title": DIAGRAM_TITLES[name], "quality_profile": "standard"},
            "components": components,
            "connections": connections,
        }
    return specs


def _architecture_views(report: dict) -> dict[str, tuple[list[tuple[str, str]], list[tuple[str, str, str]]]]:
    verified = {
        (item["source"], item["line"]): item
        for item in report.get("access_verification", {}).get("cloud_run", [])
    }
    architecture = report.get("current_architecture", {})
    scripted = {
        target["service"]: target
        for target in report.get("cloud_run_targets", []) if target["service"]
    }
    current = []
    depicted_names = set()
    deployment_ids = {}
    for service in architecture.get("services", []):
        name = service["name"]
        depicted_names.add(name)
        target = scripted.get(name)
        check = verified.get((target["source"], target["line"]), {}) if target else {}
        status = (
            f"Service found in {check['checked_project']}"
            if check.get("status") == "Service found" else "Workspace evidence"
        )
        location = check.get("region") or (target.get("region") if target else None)
        label = "\n".join(filter(None, (
            name, service["service_type"], location, f"{status} · {', '.join(service['evidence'])}",
        )))
        current.append((service["id"], label))
        if target:
            deployment_ids[(target["source"], target["line"])] = service["id"]
    for number, target in enumerate(report.get("cloud_run_targets", [])):
        if target["service"] in depicted_names:
            continue
        check = verified.get((target["source"], target["line"]), {})
        status = (
            f"Service found in {check['checked_project']}"
            if check.get("status") == "Service found"
            else "From deployment script"
        )
        reference = f"{target['source']}:{target['line']}"
        label = "\n".join(filter(None, (
            target["service"] or "Unresolved service", "Cloud Run",
            check.get("region") or target.get("region"), status, reference,
        )))
        node_id = f"script:{number}"
        current.append((node_id, label))
        deployment_ids[(target["source"], target["line"])] = node_id
    current_edges = [
        (item["source"], item["target"], f"{item['operation']} · {', '.join(item['evidence'])}")
        for item in architecture.get("connections", [])
    ]
    resources = report["resources"]
    def evidence_label(ids: list[str]) -> str:
        return f"Evidence: {', '.join(ids)}" if ids else "Evidence needed"

    proposed = [
        (resource["id"], "\n".join(filter(None, (
            resource["id"], resource["resource_type"],
            str(resource.get("settings", {}).get("region", {}).get("value") or ""),
            "Proposed · evidence needs review" if resource.get("evidence_unverified") else "Proposed",
            evidence_label(resource.get("evidence", [])),
        ))))
        for resource in resources
    ]
    dependencies = [
        (resource["id"], dependency, "\n".join((
            resource.get("dependency_operations", {}).get(dependency, "depends on"),
            evidence_label(resource.get("dependency_evidence", {}).get(dependency, [])),
        )))
        for resource in resources for dependency in resource["depends_on"]
    ]
    application = {
        service["id"] for service in architecture.get("services", [])
        if service.get("layer") == "application"
    }
    # Include cited boundaries such as the app's vector store or hosting service.
    workflow_edges = [edge for edge in current_edges if application.intersection(edge[:2])]
    workflow_ids = application | {endpoint for edge in workflow_edges for endpoint in edge[:2]}
    topology_nodes = {key: label for key, label in current if key not in application}
    hosts: dict[str, list[tuple[str, list[str]]]] = {}
    for link in architecture.get("connections", []):
        if (
            (link.get("kind") == "hosting" or link["operation"].strip().lower() == "hosts")
            and link["source"] in topology_nodes and link["target"] in application
            and link["evidence"]
        ):
            hosts.setdefault(link["target"], []).append((link["source"], link["evidence"]))
    local_calls = [
        link for link in architecture.get("connections", [])
        if link.get("kind") == "local_call"
        and link["source"] in application and link["target"] in application and link["evidence"]
    ]
    # A cited in-process call places its callee on the caller's host. Remote calls never establish placement.
    for _ in range(len(application)):
        added = False
        for link in local_calls:
            destinations = hosts.setdefault(link["target"], [])
            for host, citations in hosts.get(link["source"], []):
                if all(known != host for known, _ in destinations):
                    destinations.append((host, list(dict.fromkeys([*citations, *link["evidence"]]))))
                    added = True
        if not added:
            break
    deployment_labels = {key: label.split("\n", 1)[0] for key, label in topology_nodes.items()}
    workspace_workflow_nodes = [(key, label) for key, label in current if key in workflow_ids]
    workflow_nodes = []
    for key, label in workspace_workflow_nodes:
        if key in application:
            placements = [
                f"{deployment_labels[host]} ({', '.join(citations)})"
                for host, citations in hosts.get(key, [])
            ]
            label += "\n" + ("Runs on " + " / ".join(placements) if placements else "Hosting unverified")
        workflow_nodes.append((key, label))
    topology_edges = []
    for link in architecture.get("connections", []):
        if link.get("kind") in {"hosting", "local_call"} or link["operation"].strip().lower() == "hosts":
            continue
        source, target = link["source"], link["target"]
        sources = hosts.get(source, []) if source in application else [(source, [])]
        targets = hosts.get(target, []) if target in application else [(target, [])]
        for origin, origin_evidence in sources:
            for destination, destination_evidence in targets:
                if origin == destination:
                    continue
                ids = dict.fromkeys([*link["evidence"], *origin_evidence, *destination_evidence])
                topology_edges.append((origin, destination, f"{link['operation']} · {', '.join(ids)}"))
    for key, check in verified.items():
        host = deployment_ids.get(key)
        if host not in topology_nodes or check.get("status") != "Service found":
            continue
        reference = f"Cloud Run service configuration · {check['checked_project']}"
        for secret in check.get("secret_references", []):
            secret_id = f"live-secret:{check['checked_project']}:{secret}"
            topology_nodes[secret_id] = f"{secret}\nSecret Manager secret reference"
            topology_edges.append((host, secret_id, f"Configured to reference · {reference}"))
        if identity := (check.get("configured_template") or {}).get("runtime_service_account"):
            identity_id = f"live-identity:{identity}"
            topology_nodes[identity_id] = f"{identity}\nRuntime service account"
            topology_edges.append((host, identity_id, f"Configured to run as · {reference}"))
    proposed_hosts = {f"proposed:{key}": label for key, label in proposed}
    placements = [
        (f"proposed:{resource['id']}", component, f"Hosts (proposed)\n{evidence_label(citations)}")
        for resource in resources
        for component, citations in resource.get("application_placement", {}).items()
        if component in application
    ]
    host_ids = {host for host, _, _ in placements}
    # Resource dependencies belong to the hosting service unless stage-level usage is cited.
    hosting_dependencies = [
        (f"proposed:{source}", f"proposed:{target}", f"Host dependency (proposed) · {label}")
        for source, target, label in dependencies if f"proposed:{source}" in host_ids
    ]
    proposed_ids = host_ids | {target for _, target, _ in hosting_dependencies}
    # Prefix workspace IDs separately so a proposed resource cannot shadow an existing component.
    proposed_workflow = (
        [(f"workspace:{key}", label) for key, label in workspace_workflow_nodes]
        + [(key, label) for key, label in proposed_hosts.items() if key in proposed_ids],
        [(f"workspace:{source}", f"workspace:{target}", label) for source, target, label in workflow_edges]
        + [(host, f"workspace:{component}", label) for host, component, label in placements]
        + hosting_dependencies,
    ) if placements else ([], [])
    return {
        "current": (list(topology_nodes.items()), list(dict.fromkeys(topology_edges))),
        "proposed": (proposed, dependencies),
        "workflow": (workflow_nodes, workflow_edges),
        "proposed_workflow": proposed_workflow,
    }
