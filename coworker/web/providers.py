"""Web search providers — a keyless default + pluggable third-party services.

`duckduckgo` works with no API key (our "starting version of our own"). `tavily` and `brave`
give better results but need a key (configured via the SecretStore / env). All providers
return a uniform `list[SearchResult]`; the heavy client libs are lazy-imported.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Optional

_TIMEOUT = 20.0


@dataclass
class SearchResult:
    title: str
    url: str
    snippet: str

    def to_dict(self) -> dict:
        return {"title": self.title, "url": self.url, "snippet": self.snippet}


class WebSearchProvider(ABC):
    name: str = "base"
    # What Settings shows for this provider, and where a person gets a key (empty when the
    # provider is keyless).
    display_name: str = ""
    key_url: str = ""
    # "none" (keyless) or "required"; `requires_key` says the same for callers that check
    # one flag.
    key_mode: str = "none"
    requires_key: bool = False
    # Whether the provider can also return a page's text (`fetch_page`), so `web_fetch` can
    # go through it instead of fetching from this machine (Settings > Customize).
    supports_fetch: bool = False
    # Per-call HTTP timeout. Settings' "Test and save" shortens it for its one check.
    timeout: float = _TIMEOUT

    @abstractmethod
    def search(self, query: str, max_results: int = 5) -> list[SearchResult]: ...

    def fetch_page(self, url: str) -> str:
        """The readable text of `url`, fetched by the provider. Only for providers with
        `supports_fetch`; the rest raise."""
        raise NotImplementedError(f"{self.name} does not fetch pages")


class DuckDuckGoProvider(WebSearchProvider):
    """Keyless default via the `ddgs` library."""

    name = "duckduckgo"
    display_name = "DuckDuckGo"
    key_mode = "none"
    requires_key = False

    def search(self, query: str, max_results: int = 5) -> list[SearchResult]:
        from ddgs import DDGS

        rows = DDGS().text(query, max_results=max_results) or []
        return [
            SearchResult(
                title=r.get("title", ""),
                url=r.get("href", "") or r.get("url", ""),
                snippet=r.get("body", "") or r.get("snippet", ""),
            )
            for r in rows
        ]


class TavilyProvider(WebSearchProvider):
    name = "tavily"
    display_name = "Tavily"
    key_url = "https://tavily.com"
    key_mode = "required"
    requires_key = True
    supports_fetch = True

    def __init__(self, api_key: str) -> None:
        self.api_key = api_key

    def search(self, query: str, max_results: int = 5) -> list[SearchResult]:
        import httpx

        resp = httpx.post(
            "https://api.tavily.com/search",
            json={"api_key": self.api_key, "query": query, "max_results": max_results},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        return [
            SearchResult(
                title=r.get("title", ""),
                url=r.get("url", ""),
                snippet=r.get("content", ""),
            )
            for r in data.get("results", [])
        ]

    def fetch_page(self, url: str) -> str:
        # https://docs.tavily.com/documentation/api-reference/endpoint/extract - POST
        # {urls}, bearer auth; the text is results[].raw_content, failures land in
        # failed_results[] even on a 200.
        import httpx

        resp = httpx.post(
            "https://api.tavily.com/extract",
            headers={"Authorization": f"Bearer {self.api_key}"},
            json={"urls": [url]},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        for r in data.get("results") or []:
            if r.get("raw_content"):
                return str(r["raw_content"])
        failed = data.get("failed_results") or []
        detail = failed[0].get("error", "") if failed else "no content returned"
        raise RuntimeError(f"Tavily could not extract the page: {detail}")


class BraveProvider(WebSearchProvider):
    name = "brave"
    display_name = "Brave Search"
    key_url = "https://brave.com/search/api"
    key_mode = "required"
    requires_key = True

    def __init__(self, api_key: str) -> None:
        self.api_key = api_key

    def search(self, query: str, max_results: int = 5) -> list[SearchResult]:
        import httpx

        resp = httpx.get(
            "https://api.search.brave.com/res/v1/web/search",
            headers={
                "X-Subscription-Token": self.api_key,
                "Accept": "application/json",
            },
            params={"q": query, "count": max_results},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        return [
            SearchResult(
                title=r.get("title", ""),
                url=r.get("url", ""),
                snippet=r.get("description", ""),
            )
            for r in (data.get("web", {}) or {}).get("results", [])
        ]


_PROVIDERS = {
    "duckduckgo": DuckDuckGoProvider,
    "tavily": TavilyProvider,
    "brave": BraveProvider,
}


def build_provider(name: str, api_key: Optional[str] = None) -> WebSearchProvider:
    cls = _PROVIDERS.get(name, DuckDuckGoProvider)
    if cls.requires_key:
        if not api_key:
            raise ValueError(f"web search provider '{name}' needs an API key")
        return cls(api_key)  # type: ignore[call-arg]
    return cls()  # type: ignore[call-arg]


def provider_names() -> list[str]:
    return list(_PROVIDERS)


def provider_class(name: str) -> Optional[type[WebSearchProvider]]:
    return _PROVIDERS.get(name)


_VERIFY_TIMEOUT = 10.0


def verify_key(name: str, api_key: str) -> Optional[str]:
    """Run one search with `api_key` ("Test and save"). None when it worked, else the
    provider's error text, with the key scrubbed should a library echo it."""
    try:
        provider = build_provider(name, api_key)
        provider.timeout = _VERIFY_TIMEOUT
        provider.search("openworker", max_results=1)
    except Exception as exc:  # noqa: BLE001 - the text goes to the person as-is
        text = str(exc) or exc.__class__.__name__
        return text.replace(api_key, "***") if api_key else text
    return None
