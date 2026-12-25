import pytest

from cloud_architect.assessment.cloud_run_verification import verify_revision

REVISION = "projects/demo/locations/us-central1/services/api/revisions/api-v2"


@pytest.mark.parametrize(("tagged_revision", "ready", "http", "failure"), [
    ("api-v2", True, 200, None),
    ("api-v1", True, 200, "No smoke-test tag"),
    ("api-v2", False, 200, "expected revision ready"),
    ("api-v2", True, 503, "returned 503"),
])
def test_verifier_probes_only_the_expected_healthy_revision(tagged_revision, ready, http, failure):
    def get(url):
        if url.endswith(REVISION):
            return {"name": REVISION, "conditions": [{
                "type": "Ready", "state": "CONDITION_SUCCEEDED" if ready else "CONDITION_FAILED",
            }]}
        return {"uri": "https://api.run.app", "trafficStatuses": [{
            "tag": "verify", "revision": tagged_revision, "uri": "https://verify---api.run.app",
        }]}

    calls = []

    def probe(url, audience):
        calls.append((url, audience))
        return http

    if failure:
        with pytest.raises(ValueError, match=failure):
            verify_revision(REVISION, "verify", "/health", get=get, probe=probe)
        assert bool(calls) == (ready and tagged_revision == "api-v2")
    else:
        assert verify_revision(REVISION, "canary,verify", "/health", get=get, probe=probe)["outcome"] == "pass"
        assert calls == [("https://verify---api.run.app/health", "https://api.run.app")]
