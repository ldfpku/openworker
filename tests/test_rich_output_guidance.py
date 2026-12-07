"""The diagrams-and-formulas block (agent._RICH_OUTPUT_GUIDANCE) reaches every agent's system
prompt, and its Mermaid rules stay the ones the GUI renderer is built around
(surfaces/gui/src/components/mdcode — its tests parse the same examples with mermaid@11)."""

from __future__ import annotations

from coworker.agent import _RICH_OUTPUT_GUIDANCE, build_engine
from coworker.agents import code_agent, cowork_agent
from coworker.providers.base import ModelCapabilities


class _StubProvider:
    def complete(self, **_kw):  # pragma: no cover - never invoked at build time
        from coworker.providers import AssistantTurn

        return AssistantTurn()

    def capabilities(self, _model):  # pragma: no cover
        return ModelCapabilities()


def test_every_agent_gets_the_guidance(tmp_path):
    for agent in (cowork_agent(), code_agent()):
        engine = build_engine(agent=agent, workspace=tmp_path, provider=_StubProvider())
        try:
            assert _RICH_OUTPUT_GUIDANCE in engine.messages[0]["content"], agent.name
        finally:
            engine.executor.close()


def test_guidance_teaches_the_mermaid_subset_that_parses():
    g = _RICH_OUTPUT_GUIDANCE
    # the failures seen from local models, each named with its fix
    assert "```mermaid" in g
    assert 'gm["总经理"]' in g  # ASCII id + quoted label
    assert "never the word `end`" in g
    assert '|"直属"|' in g  # quoted edge label
    assert "Never →" in g and "full-width ｜" in g
    # org charts: standard unit/title names only — no names, duties or headcount in boxes
    assert "组织架构图" in g
    assert "ONLY that unit's or title's" in g
    assert "Never put person names, duties" in g
    assert "<br>三实体" not in g  # the examples themselves stay concise
    # math delimiters the renderer typesets natively
    assert "$E=mc^2$" in g and "$$` on its own lines" in g
    # IM relays can't render either
    assert "WeChat" in g
