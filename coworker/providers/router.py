"""ProviderRouter — one `ProviderClient` that dispatches by the `provider:` prefix of a model
string to a per-provider client, built lazily from its SecretStore profile and cached.

This is the single provider the `SessionManager` hands to every engine, so `complete()/stream()`
(which already receive the full model string per-call) route themselves: `ollama:llama3.3` →
the Ollama client (Ollama's OpenAI-compatible `/v1`), bare `gpt-5.5` → the default (OpenAI). The
prefix is stripped before delegating, since the underlying SDKs want the bare model name.

Config changes (a new key, a new Ollama URL) call `invalidate()` to drop cached clients, so
existing engines pick up the change without a rebuild.
"""

from __future__ import annotations

import threading
from typing import Any, Optional

from .base import ProviderClient
from .capabilities import capabilities_for
from .registry import RETIRED_PROVIDERS, build_provider_client, get_descriptor, retired_provider_error


# The provider a model id with no `provider:` prefix runs on.
DEFAULT_PROVIDER = "openai"


def canonical_model(model: str) -> str:
    """The one spelling of a model id that the app compares and stores.

    A prefix naming the default provider says nothing a bare id doesn't: `openai:gpt-5.5`
    and `gpt-5.5` both run on OpenAI, so the prefix is dropped. Every other prefix
    (`anthropic:`, `ollama:`, the company gateway's `aigw:` ...) is kept as written. The GUI
    applies the same rule (`surfaces/gui/src/modelNames.ts`, `canonicalModel`).
    """
    model = (model or "").strip()
    prefix = DEFAULT_PROVIDER + ":"
    if model.startswith(prefix) and len(model) > len(prefix):
        return model[len(prefix):]
    return model


def same_model(a: str, b: str) -> bool:
    """Do two model ids name the same model (see `canonical_model`)?"""
    return canonical_model(a) == canonical_model(b)


class ProviderRouter(ProviderClient):
    def __init__(
        self,
        secrets: Any = None,
        *,
        default_provider: str = DEFAULT_PROVIDER,
        on_use: Any = None,
        on_build: Any = None,
    ) -> None:
        self._secrets = secrets
        self._default = default_provider
        self._clients: dict[str, ProviderClient] = {}
        self._lock = threading.Lock()
        # Optional callable(provider_name) fired when a completion is dispatched — drives the
        # Settings pane's "Last used" line. Best-effort: its failures never break a model call.
        self._on_use = on_use
        # Optional callable(provider_name, client) fired once per freshly built client,
        # before it is cached. A builder only ever sees the SecretStore profile; this is
        # how the owner of the router hands a client something that lives elsewhere (the
        # SessionManager binds the AI Gateway's per-person model list this way). Best-effort
        # like `on_use`: a failing hook leaves the client as built.
        self._on_build = on_build

    def _note_use(self, model: str) -> None:
        if self._on_use is None:
            return
        try:
            self._on_use(self._provider_name(model))
        except Exception:
            pass

    def is_local_model(self, model: str) -> bool:
        """Whether compaction should hand this self-managed session to the gateway.

        Ollama and custom OpenAI-compatible endpoints are both self-managed. A custom
        endpoint may be a local server exposed through a company domain, so its URL host
        cannot reliably classify the deployment location.
        """
        from ..compaction import is_local_model

        return is_local_model(model) or self._provider_name(model) == "custom"

    # -- routing ----------------------------------------------------------------
    def _provider_name(self, model: str) -> str:
        """The provider for a model: the `prefix` of `prefix:rest` if it's a known provider,
        else the default. (A colon that isn't a known provider — unlikely — falls through.)
        """
        if ":" in model:
            prefix = model.split(":", 1)[0]
            if prefix in RETIRED_PROVIDERS:
                raise ValueError(retired_provider_error(prefix))
            if get_descriptor(prefix) is not None:
                return prefix
        return self._default

    def _client_for(self, model: str) -> ProviderClient:
        name = self._provider_name(model)
        with self._lock:
            client = self._clients.get(name)
            if client is None:
                profile = {}
                if self._secrets is not None:
                    profile = self._secrets.get(f"provider:{name}") or {}
                client = build_provider_client(name, profile, self._secrets)
                if self._on_build is not None:
                    try:
                        self._on_build(name, client)
                    except Exception:
                        pass
                self._clients[name] = client
            return client

    @staticmethod
    def _bare(model: str) -> str:
        """Strip a KNOWN provider prefix; the underlying SDK wants the bare model name. A model
        whose first segment isn't a provider (e.g. `qwen2.5-coder:32b` — a version tag, not a
        prefix) is returned unchanged, so the colon isn't mistaken for a provider separator.
        """
        if ":" in model:
            prefix, rest = model.split(":", 1)
            if get_descriptor(prefix) is not None:
                return rest
        return model

    def invalidate(self, name: Optional[str] = None) -> None:
        """Drop cached client(s) so the next call rebuilds with fresh config."""
        with self._lock:
            if name is None:
                self._clients.clear()
            else:
                self._clients.pop(name, None)

    # -- ProviderClient ---------------------------------------------------------
    def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]] = None,
        **settings: Any,
    ):
        self._note_use(model)
        return self._client_for(model).complete(
            model=self._bare(model), messages=messages, tools=tools, **settings
        )

    def stream(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]] = None,
        **settings: Any,
    ):
        self._note_use(model)
        return self._client_for(model).stream(
            model=self._bare(model), messages=messages, tools=tools, **settings
        )

    def capabilities(self, model: str):
        return capabilities_for(model)
