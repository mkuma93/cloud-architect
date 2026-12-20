import io

import pytest

from cloud_architect.services import search


def test_uploaded_key_is_used_without_changing_server_key(monkeypatch):
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "server-key")
    uploaded = search.read_brave_key_json(b'{"key":"session-key","base_url":"https://example.invalid"}')
    tokens = []

    def urlopen(request, **kwargs):
        assert request.full_url.startswith(search.SEARCH_ENDPOINT)
        tokens.append(request.get_header("X-subscription-token"))
        return io.StringIO('{"web":{"results":[]}}')

    monkeypatch.setattr(search, "urlopen", urlopen)
    search.search_gcp_docs("Cloud Run", api_key=uploaded)
    search.search_gcp_docs("Cloud Run")
    assert tokens == ["session-key", "server-key"]


def test_invalid_key_export_does_not_expose_contents():
    with pytest.raises(ValueError, match="valid Brave Search API key") as exc:
        search.read_brave_key_json(b'{"key":"private-text",')
    assert "private-text" not in str(exc.value)
