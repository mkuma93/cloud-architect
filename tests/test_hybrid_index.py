from llama_index.core import Document, MockEmbedding

from cloud_architect.services.hybrid_index import HybridWorkspaceIndex


def test_hybrid_retrieval_traces_terraform_and_document_evidence():
    subnet = "google_compute_subnetwork.private"
    documents = [
        Document(
            text='resource "google_compute_subnetwork" "private" { name = "private" }',
            metadata={"source": "infra/network.tf"},
        ),
        Document(
            text=(
                'resource "google_compute_instance" "app" {\n'
                f'  network_interface {{ subnetwork = {subnet}.id }}\n'
                '}\n'
            ),
            metadata={"source": "infra/app.tf"},
        ),
        Document(
            text=(
                'resource "google_compute_instance" "other" {\n'
                f'  # This comment mentions {subnet}.id\n'
                '  name = "other"\n'
                '}\n'
            ),
            metadata={"source": "infra/other.tf"},
        ),
        Document(
            text=f"The proposed design uses {subnet}.",
            metadata={"source": "doc/design.pdf", "category": "docs", "page": 7},
        ),
        Document(
            text="Proposed deployment diagram",
            metadata={
                "source": "doc/design.pdf", "category": "docs", "page": 7,
                "kind": "picture", "reference": "#/pictures/0",
            },
        ),
    ]
    index = HybridWorkspaceIndex(documents, MockEmbedding(embed_dim=8))
    results = index.retrieve(f"What depends on {subnet}?", vector_limit=1)

    dependents = [
        result["citation"] for result in results
        if any(route["relationship"] == "depended_on_by" for route in result["routes"])
    ]
    assert [(item["source"], item["line_start"], item["status"]) for item in dependents] == [
        ("infra/app.tf", 1, "declared"),
    ]
    assert any(
        result["citation"].get("reference") == "#/pictures/0"
        and result["citation"].get("status") == "documented"
        and any(route["relationship"] == "same_source_page" for route in result["routes"])
        for result in results
    )
