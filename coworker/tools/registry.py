"""Tool registry — wraps callables (incl. aisuite toolkit tools) into a registry the
runtime owns: JSON schemas for the model, plus execution. Permission checks live in the
PermissionEngine and are applied by the turn engine, not here.

Schema generation is reused from aisuite (`Tools`) so we don't reimplement
docstring/type-hint → JSON-schema extraction.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional

from aisuite.utils.tools import Tools


@dataclass
class ToolSpec:
    name: str
    schema: dict[str, Any]  # OpenAI-format function tool schema
    func: Callable[..., Any]
    metadata: Any = None  # aisuite ToolMetadata or None


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}
        # name → the loader that would register it (see tools/deferred.py). Held-back
        # tools are absent from schemas() but NOT unknown: their names travel anyway —
        # the loader's own description lists them, a resumed transcript contains past
        # calls, and prompts elsewhere in the app name them outright (the team-lead
        # backstop asks for `sleep_until`). So a call that names one materialises the
        # set instead of failing; see `get`.
        self._deferred: dict[str, Callable[[], Any]] = {}
        self._held_back: dict[str, ToolSpec] = {}

    def register(
        self,
        func: Callable[..., Any],
        *,
        metadata: Any = None,
        schema: Optional[dict[str, Any]] = None,
    ) -> ToolSpec:
        name = getattr(func, "__name__", None)
        if not name:
            raise ValueError("Tool function must have a __name__.")
        meta = metadata or getattr(func, "__aisuite_tool_metadata__", None)
        # Allow an explicit schema override (param or a `__coworker_schema__` attribute)
        # for tools whose signature can't be auto-converted to a valid JSON schema.
        resolved_schema = (
            schema or getattr(func, "__coworker_schema__", None) or _schema_for(func)
        )
        spec = ToolSpec(name=name, schema=resolved_schema, func=func, metadata=meta)
        if self._held_back.pop(name, None) is not None:
            self._deferred.pop(name, None)
        self._tools[name] = spec
        return spec

    def register_all(self, funcs: list[Callable[..., Any]]) -> None:
        for func in funcs:
            self.register(func)

    def defer(self, names: list[str], loader: Callable[[], Any]) -> None:
        """Declare that `names` exist but aren't registered yet, and that calling
        `loader` registers them. Names already registered win — deferral only ever adds
        a fallback, never hides a live tool."""
        for name in names:
            self._deferred.setdefault(name, loader)

    def hold_back(self, names: list[str]) -> list[str]:
        """The back half of on-demand loading for a tool that's already REGISTERED, not
        one built lazily from scratch: `defer()` supplies a loader for a name that never
        existed yet (a connector set, a scheduling toolset); `hold_back` takes a live
        ToolSpec out of `_tools` and re-files it under `_deferred` behind a loader that
        just puts the SAME spec back — registration is unaffected, only when it re-enters
        schemas() moves later, to whenever the model names it. Names not currently
        registered are skipped (not an error): a persona that never registered a given
        tool — no messaging ⇒ no `send_file`, the lead role ⇒ no `propose_plan` — ends up
        in exactly the same place either way. Returns the names actually moved, so a
        caller can build user-facing text from what really happened instead of the
        requested list."""
        moved: list[str] = []
        for name in names:
            spec = self._tools.pop(name, None)
            if spec is None:
                continue
            self._held_back[name] = spec

            def _reinstate(spec: ToolSpec = spec) -> None:
                self._held_back.pop(spec.name, None)
                self._tools[spec.name] = spec

            self._deferred[name] = _reinstate
            moved.append(name)
        return moved

    def names(self) -> list[str]:
        return list(self._tools)

    def clone(self, *, exclude: Optional[set[str]] = None) -> "ToolRegistry":
        """A new registry over the same ToolSpecs, minus `exclude` — how a background
        subagent inherits its parent's tools without the spawn tools themselves (no
        recursion). Held-back / deferred loaders are not carried: a child only gets what
        is registered and visible now."""
        out = ToolRegistry()
        for name, spec in self._tools.items():
            if exclude and name in exclude:
                continue
            out._tools[name] = spec
        return out

    def get(self, name: str) -> Optional[ToolSpec]:
        """The tool, materialising its deferred set first if that's where it lives.
        Every caller that resolves a tool call goes through here (permission lookup,
        parallel-safety, execution), so a model that calls a held-back tool by name gets
        it — one silent load instead of a confusing "no such tool"."""
        spec = self._tools.get(name)
        if spec is None and name in self._deferred:
            self._deferred.pop(name)()
            spec = self._tools.get(name)
        return spec

    def schemas(self, *, include_held_back: bool = False) -> list[dict[str, Any]]:
        """Return offered schemas without materialising held-back or deferred tools."""
        specs = list(self._tools.values())
        if include_held_back:
            specs.extend(self._held_back.values())
        return [spec.schema for spec in specs]

    def execute(self, name: str, arguments: Optional[dict[str, Any]] = None) -> Any:
        spec = self.get(name)
        if spec is None:
            raise KeyError(f"Tool not registered: {name}")
        return spec.func(**(arguments or {}))


def _schema_for(func: Callable[..., Any]) -> dict[str, Any]:
    """Generate one OpenAI-format tool schema via aisuite's schema generator."""
    return Tools([func]).tools(format="openai")[0]
