"""Upstream OPE-252: a vendor list that carries a dated id (`claude-sonnet-4-6-20260115`) folds
into the curated undated row (`claude-sonnet-4-6`): one row, on the key, the listing's facts
used, both spellings addable. A dated id with no curated twin stays its own row. The company
gateway (`aigw`) is exact and never folds."""

from __future__ import annotations

from coworker.server.manager import SessionManager


def _catalog(mgr, name, rows):
    mgr._model_catalog[name] = {
        "fetched_at": "2026-01-01T00:00:00+00:00",
        "models": [
            {"id": i, "label": label, "context_window": ctx} for i, label, ctx in rows
        ],
        "error": None,
    }


def _mgr(tmp_path) -> SessionManager:
    return SessionManager(data_dir=tmp_path / "data")


ROWS = [
    ("claude-sonnet-4-6-20260115", "Claude Sonnet 4.6", 200_000),
    ("claude-ghost-20240101", "Ghost", None),
]


def test_the_alias_base_strips_only_a_trailing_eight_digit_date():
    base = SessionManager._alias_base
    assert base("claude-sonnet-4-6-20260115") == "claude-sonnet-4-6"
    assert base("claude-sonnet-4-6") == "claude-sonnet-4-6"
    assert base("gpt-4-0613") == "gpt-4-0613"
    assert base("model-2026011") == "model-2026011"


def test_a_dated_listing_keeps_the_curated_undated_row_in_the_picker(tmp_path):
    mgr = _mgr(tmp_path)
    _catalog(mgr, "anthropic", ROWS)
    in_effect = mgr._matrix_ids_in_effect()
    assert "anthropic:claude-sonnet-4-6" in in_effect  # its dated twin is on the key
    assert "anthropic:claude-fable-5" not in in_effect  # not listed at all: still culled


def test_suggestions_fold_the_dated_id_into_one_row(tmp_path):
    mgr = _mgr(tmp_path)
    _catalog(mgr, "anthropic", ROWS)
    sugg = mgr._suggested_models("anthropic")
    assert "claude-sonnet-4-6" in sugg
    assert "claude-sonnet-4-6-20260115" not in sugg  # folded
    assert "claude-ghost-20240101" in sugg  # no curated twin: its own row


def test_a_listing_with_both_spellings_still_gives_one_row(tmp_path):
    mgr = _mgr(tmp_path)
    _catalog(
        mgr,
        "anthropic",
        [("claude-sonnet-4-6", "A", None), ("claude-sonnet-4-6-20260115", "B", None)],
    )
    sugg = mgr._suggested_models("anthropic")
    assert sugg == ["claude-sonnet-4-6"]


def test_the_undated_row_uses_the_listings_facts(tmp_path):
    mgr = _mgr(tmp_path)
    _catalog(mgr, "anthropic", ROWS)
    mgr.secrets.put("provider:anthropic", {"api_key": "k"})
    labels, windows = mgr._catalog_metadata()
    assert labels["anthropic:claude-sonnet-4-6"] == "Claude Sonnet 4.6"
    assert windows["anthropic:claude-sonnet-4-6"] == 200_000
    assert labels["anthropic:claude-sonnet-4-6-20260115"] == "Claude Sonnet 4.6"


def test_both_spellings_can_be_added(tmp_path):
    mgr = _mgr(tmp_path)
    _catalog(mgr, "anthropic", ROWS)
    assert mgr.add_model("anthropic:claude-sonnet-4-6")["ok"] is True
    assert mgr.add_model("anthropic:claude-sonnet-4-6-20260115")["ok"] is True


def test_the_gateway_never_folds(tmp_path):
    mgr = _mgr(tmp_path)
    _catalog(
        mgr,
        "aigw",
        [("anthropic/claude-sonnet-4-6-20260115", "Dated", None)],
    )
    # An exact allowlist: the dated id does not make an undated one available.
    assert not any(m.endswith("claude-sonnet-4-6") for m in mgr._matrix_ids_in_effect() if m.startswith("aigw:"))
    assert mgr._suggested_models("aigw") == ["anthropic/claude-sonnet-4-6-20260115"]
