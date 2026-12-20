from cloud_architect.services.workspace_loader import discover_workspace_files


def test_discovers_alternate_repo_layout_and_ignores_sensitive_files(tmp_path):
    expected = {
        "app.py": "application",
        "apps/api/main.py": "application",
        "cloudbuild.gpu.yaml": "infra",
        "Dockerfile.gpu": "infra",
        "deploy/cloud_run.sh": "infra",
        ".github/workflows/deploy.yaml": "infra",
        "DEPLOYMENT.md": "docs",
        "docs/design.md": "docs",
        "modules/network/main.tf": "infra",
    }
    excluded = (
        ".env", ".streamlit/secrets.toml", "deploy/credentials.json", "deploy/service-account.json",
        "deploy/terraform.tfstate.backup", "data/export.json", "outputs/manifest.yaml",
    )
    for name in (*expected, *excluded):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("synthetic content")
    (tmp_path / "linked.py").symlink_to(tmp_path / "app.py")
    assert {item.source: item.category for item in discover_workspace_files(tmp_path)} == expected
