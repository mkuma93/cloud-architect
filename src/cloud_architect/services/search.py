"""Look up official Google Cloud documentation using a public search query."""

import json
import os
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

SEARCH_ENDPOINT = "https://api.search.brave.com/res/v1/web/search"


@dataclass(frozen=True)
class SearchResult:
    title: str
    url: str
    snippet: str


class DocumentationSearchError(RuntimeError):
    """The documentation search backend could not complete the request."""


def read_brave_key_json(contents: bytes) -> str:
    if len(contents) > 32_768:
        raise ValueError("The API key export is too large.")
    try:
        payload = json.loads(contents)
    except (UnicodeError, ValueError):
        raise ValueError("Upload a valid Brave Search API key JSON export.") from None
    key = payload.get("key") if isinstance(payload, dict) else None
    if not isinstance(key, str) or not key.strip() or len(key) > 512:
        raise ValueError("The Brave Search JSON must contain a nonempty key field.")
    key = key.strip()
    if not all(33 <= ord(character) <= 126 for character in key):
        raise ValueError("The Brave Search API key contains invalid characters.")
    return key


def search_gcp_docs(query: str, *, limit: int = 5, api_key: str | None = None) -> list[SearchResult]:
    """Return official docs for a query phrased using public terminology."""
    query = query.strip()
    if not query:
        raise ValueError("Enter a documentation search query.")
    if not 1 <= limit <= 20:
        raise ValueError("Search limit must be between 1 and 20.")

    scoped_query = f"{query} site:docs.cloud.google.com"
    if len(scoped_query) > 600 or len(scoped_query.split()) > 75:
        raise ValueError("Shorten the documentation search query.")

    api_key = (api_key if api_key is not None else os.environ.get("BRAVE_SEARCH_API_KEY", "")).strip()
    if not api_key:
        raise DocumentationSearchError("Set BRAVE_SEARCH_API_KEY to enable documentation search.")

    params = urlencode({"q": scoped_query, "count": 20, "text_decorations": "false"})
    request = Request(
        f"{SEARCH_ENDPOINT}?{params}",
        headers={"Accept": "application/json", "X-Subscription-Token": api_key},
    )
    try:
        with urlopen(request, timeout=10) as response:
            payload = json.load(response)
    except HTTPError as exc:
        raise DocumentationSearchError(f"Documentation search returned HTTP {exc.code}.") from exc
    except (URLError, TimeoutError, ValueError) as exc:
        raise DocumentationSearchError("Could not read a documentation search response.") from exc

    results = []
    seen = set()
    for item in payload.get("web", {}).get("results", []):
        url = item["url"]
        link = urlsplit(url)
        if link.scheme != "https" or link.netloc != "docs.cloud.google.com":
            continue
        page = link._replace(query="", fragment="").geturl()
        if page in seen:
            continue
        seen.add(page)
        results.append(SearchResult(item["title"], url, item.get("description", "")))
        if len(results) == limit:
            break
    return results
