"""Run an authenticated HTTP smoke test against exactly the rendered revision."""

import json
import os
import re
from collections.abc import Callable
from urllib.parse import urlsplit

RUN_API = "https://run.googleapis.com/v2"
REVISION = re.compile(r"projects/[a-z0-9-]+/locations/[a-z0-9-]+/services/[a-z0-9-]+/revisions/[a-z0-9-]+")


def verify_revision(
    revision: str, tag: str, path: str, *,
    get: Callable[[str], dict], probe: Callable[[str, str], int],
) -> dict:
    if not REVISION.fullmatch(revision):
        raise ValueError("Verification requires a full Cloud Run revision name.")
    if not re.fullmatch(r"/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]*", path) or ".." in path.split("/"):
        raise ValueError("Use a simple absolute HTTP smoke-test path.")
    revision_record = get(f"{RUN_API}/{revision}")
    if revision_record.get("name", "").split("/", 2)[-1] != revision.split("/", 2)[-1] or not any(
        condition.get("type") == "Ready" and condition.get("state") == "CONDITION_SUCCEEDED"
        for condition in revision_record.get("conditions", [])
    ):
        raise ValueError("Cloud Run did not report the expected revision ready.")
    service = revision.split("/revisions/")[0]
    record = get(f"{RUN_API}/{service}")
    audience = _run_origin(record.get("uri", ""))
    tags = set(tag.split(","))
    routes = {
        item.get("uri", "") for item in record.get("trafficStatuses", [])
        if item.get("tag") in tags
        and (item.get("revision") or "").rsplit("/", 1)[-1] == revision.rsplit("/", 1)[-1]
    }
    if not routes:
        raise ValueError("No smoke-test tag routes to the expected revision.")
    url = _run_origin(sorted(routes)[0]) + path
    status = probe(url, audience)
    if not 200 <= status < 300:
        raise ValueError(f"The expected revision's HTTP smoke test returned {status}.")
    return {"outcome": "pass", "revision": revision, "http_status": status}


def _run_origin(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https" or not parsed.hostname or not parsed.hostname.endswith(".run.app")
        or parsed.netloc != parsed.hostname or parsed.path not in ("", "/")
        or parsed.query or parsed.fragment
    ):
        raise ValueError("Cloud Run did not return an eligible HTTPS service origin.")
    return f"https://{parsed.hostname}"


def main() -> None:
    import google.auth
    import requests
    from google.auth.transport.requests import AuthorizedSession, Request
    from google.oauth2 import id_token

    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    with AuthorizedSession(credentials) as session:
        def get(url: str) -> dict:
            response = session.get(url, timeout=10, allow_redirects=False)
            response.raise_for_status()
            return response.json()

        def probe(url: str, audience: str) -> int:
            token = id_token.fetch_id_token(Request(), audience)
            with requests.get(
                url, headers={"Authorization": f"Bearer {token}"}, timeout=10, allow_redirects=False, stream=True,
            ) as response:
                return response.status_code

        result = verify_revision(
            os.environ["CLOUDARCHITECT_EXPECTED_REVISION"], os.environ["CLOUDARCHITECT_VERIFY_TAG"],
            os.getenv("CLOUDARCHITECT_VERIFY_PATH", "/"), get=get, probe=probe,
        )
        print(json.dumps(result))


if __name__ == "__main__":
    main()
