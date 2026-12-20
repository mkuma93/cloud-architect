from cloud_architect.assessment.dependency_checks import check_dependency_metadata


def test_named_dependencies_use_metadata_endpoints_only():
    calls = []

    def get(url):
        calls.append(url)
        if "/b/" in url:
            return {"name": "artifacts", "location": "AUSTRALIA-SOUTHEAST1", "storageClass": "STANDARD"}
        if "/secrets/" in url:
            assert "/versions/" not in url
            return {"name": "projects/demo/secrets/key", "replication": {"automatic": {}}}
        return {"name": "projects/demo/topics/notifications", "messageRetentionDuration": "3600s"}

    results = check_dependency_metadata(
        "demo", {"bucket": ["artifacts"], "secret": ["key", "projects/other/secrets/key"],
                 "topic": ["notifications"]}, get,
    )
    assert len(calls) == 3
    assert results[0]["configuration"]["Location"] == "AUSTRALIA-SOUTHEAST1"
    assert results[1]["configuration"]["Replication"] == "Automatic"
    assert results[2]["status"] == "Couldn’t verify"
    assert results[3]["configuration"]["Topic retention"] == "3600s"
