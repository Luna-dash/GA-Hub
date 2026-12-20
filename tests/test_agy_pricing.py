"""Tests for externalized model pricing, date schedules, long-context tiers, and orchestrator split billing."""

from __future__ import annotations

import json
from datetime import date

import pytest

from server.services import agy_models, agy_pricing


def test_pricing_catalog_loads_without_hardcoded_user_file(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_pricing._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_models._paths, "ADMIN_DATA", tmp_path)

    cat = agy_pricing.load_pricing_catalog()
    assert cat["default_fallback_model"] == "gemini-4-carbon"
    assert "gemini-4-neon" in cat["models"]
    assert "gemini-4-carbon" in cat["models"]
    assert "gemini-4-argon" in cat["models"]
    assert "gemini-helium" in cat["models"]
    assert "gemini-4-hydrogen" in cat["models"]
    assert "gemini-3.8-flash" in cat["models"]
    assert "gemini-3.1-pro" in cat["models"]
    assert "claude-opus-5-5" in cat["models"]
    assert "claude-sonnet-5-5" in cat["models"]
    assert "gpt-oss-120b" in cat["models"]


def test_date_aware_promo_schedules(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_pricing._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_models._paths, "ADMIN_DATA", tmp_path)

    for model_id in ("gemini-4-carbon-high", "gemini-4-argon"):
        promo = agy_pricing.calculate_run_cost(
            model=model_id,
            usage={"input_tokens": 2_000_000, "cache_read_tokens": 1_000_000, "output_tokens": 1_000_000},
            run_date=date(2026, 11, 30),
        )
        assert promo["estimated_cost_usd"] == pytest.approx(12.1)

        std = agy_pricing.calculate_run_cost(
            model=model_id,
            usage={"input_tokens": 2_000_000, "cache_read_tokens": 1_000_000, "output_tokens": 1_000_000},
            run_date=date(2026, 12, 1),
        )
        assert std["estimated_cost_usd"] == pytest.approx(24.2)

    flash_promo = agy_pricing.resolve_model_rates("gemini-3.8-flash", run_date=date(2026, 12, 31))
    assert flash_promo.standard.input == pytest.approx(0.75)
    assert flash_promo.standard.output == pytest.approx(3.75)

    flash_std = agy_pricing.resolve_model_rates("gemini-3.8-flash", run_date=date(2027, 1, 1))
    assert flash_std.standard.input == pytest.approx(1.5)
    assert flash_std.standard.output == pytest.approx(7.5)


def test_per_step_long_context_tier_and_anthropic_cache_write(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_pricing._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_models._paths, "ADMIN_DATA", tmp_path)

    # Gemini 3.1 Pro via legacy alias `gemini-3-pro-high`: step1 <= 200k, step2 > 200k
    res_lc = agy_pricing.calculate_run_cost(
        model="gemini-3-pro-high",
        usage={"input_tokens": 360_000, "cache_read_tokens": 250_000, "output_tokens": 2_000},
        step_usages=[
            {
                "kind": "PLANNER_RESPONSE",
                "step_index": 1,
                "model": "gemini-3-pro-high",
                "input_tokens": 50_000,
                "cache_read_tokens": 100_000,
                "output_tokens": 1_000,
            },
            {
                "kind": "PLANNER_RESPONSE",
                "step_index": 2,
                "model": "gemini-3-pro-high",
                "input_tokens": 60_000,
                "cache_read_tokens": 150_000,
                "output_tokens": 1_000,
            },
        ],
    )
    assert res_lc["estimated_cost_usd"] == pytest.approx(0.45)
    assert len(res_lc["model_breakdown"]) == 1
    assert res_lc["model_breakdown"][0]["model"] == "gemini-3.1-pro"
    assert res_lc["model_breakdown"][0]["calls"] == 2
    assert res_lc["model_breakdown"][0]["input_tokens"] == 360_000

    # Anthropic cache_write (1.25x) + non-double-counted thinking_tokens subset
    res_claude = agy_pricing.calculate_run_cost(
        model="claude-sonnet-5-5-thinking",
        usage={
            "input_tokens": 1_000_000,
            "cache_read_tokens": 500_000,
            "cache_write_tokens": 200_000,
            "output_tokens": 100_000,
            "thinking_tokens": 50_000,
        },
    )
    assert res_claude["estimated_cost_usd"] == pytest.approx(2.15)

    # Non-orchestrator run must keep role="model" even when saved profile orchestrator roles exist
    non_orch = agy_pricing.calculate_run_cost(
        model="gemini-4-hydrogen-high",
        orchestrator_planner="gemini-4-neon",
        orchestrator_executor="claude-sonnet-5-5",
        usage={"input_tokens": 100_000, "cache_read_tokens": 0, "output_tokens": 1_000},
    )
    assert non_orch["model_breakdown"][0]["role"] == "model"
    assert non_orch["model_breakdown"][0]["model"] == "gemini-4-hydrogen"

    # Non-orchestrator /compact (CHECKPOINT without step model or prior parent step)
    # must attribute to the run's actual model rather than a saved orchestrator planner.
    non_orch_compact = agy_pricing.calculate_run_cost(
        model="gemini-4-hydrogen-medium",
        orchestrator_planner="gemini-4-carbon-high",
        orchestrator_executor="gemini-4-hydrogen-high",
        usage={"input_tokens": 1_000_000, "cache_read_tokens": 0, "output_tokens": 10_000, "model_calls": 1},
        step_usages=[
            {
                "kind": "CHECKPOINT",
                "step_index": 7993,
                "model": "",
                "input_tokens": 1_000_000,
                "cache_read_tokens": 0,
                "output_tokens": 10_000,
            },
        ],
    )
    assert len(non_orch_compact["model_breakdown"]) == 1
    assert non_orch_compact["model_breakdown"][0]["model"] == "gemini-4-hydrogen"
    assert non_orch_compact["model_breakdown"][0]["role"] == "compaction"
    assert non_orch_compact["model_breakdown"][0]["calls"] == 1

    # Orchestrator /compact without prior step still falls back to orchestrator planner
    orch_compact = agy_pricing.calculate_run_cost(
        model="gemini-pro-orchestrator-neon",
        orchestrator_planner="gemini-4-neon-high",
        orchestrator_executor="gemini-4-hydrogen-high",
        usage={"input_tokens": 100_000, "cache_read_tokens": 0, "output_tokens": 1_000, "model_calls": 1},
        step_usages=[
            {
                "kind": "CHECKPOINT",
                "step_index": 1,
                "model": "",
                "input_tokens": 100_000,
                "cache_read_tokens": 0,
                "output_tokens": 1_000,
            },
        ],
    )
    assert orch_compact["model_breakdown"][0]["model"] == "gemini-4-neon"
    assert orch_compact["model_breakdown"][0]["role"] == "compaction"

    # Explicit model on CHECKPOINT preserves role="compaction" and uses the step's model
    explicit_compact = agy_pricing.calculate_run_cost(
        model="gemini-4-neon",
        orchestrator_planner="gemini-4-carbon-high",
        usage={"input_tokens": 100_000, "cache_read_tokens": 0, "output_tokens": 1_000, "model_calls": 1},
        step_usages=[
            {
                "kind": "CHECKPOINT",
                "step_index": 2,
                "model": "gemini-4-hydrogen-high",
                "input_tokens": 100_000,
                "cache_read_tokens": 0,
                "output_tokens": 1_000,
            },
        ],
    )
    assert explicit_compact["model_breakdown"][0]["model"] == "gemini-4-hydrogen"
    assert explicit_compact["model_breakdown"][0]["role"] == "compaction"


def test_orchestrator_per_call_split_and_reconciliation(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_pricing._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_models._paths, "ADMIN_DATA", tmp_path)

    res = agy_pricing.calculate_run_cost(
        model="gemini-pro-orchestrator-neon",
        orchestrator_planner="gemini-4-neon-high",
        orchestrator_executor="claude-sonnet-5-5",
        usage={
            "input_tokens": 600_000,
            "cache_read_tokens": 250_000,
            "cache_write_tokens": 0,
            "output_tokens": 42_000,
            "thinking_tokens": 5_000,
        },
        step_usages=[
            {
                "kind": "PLANNER_RESPONSE",
                "step_index": 1,
                "model": "gemini-pro-orchestrator-neon",
                "input_tokens": 100_000,
                "cache_read_tokens": 0,
                "output_tokens": 10_000,
            },
            {
                "kind": "CHECKPOINT",
                "step_index": 2,
                "model": "",
                "input_tokens": 0,
                "cache_read_tokens": 100_000,
                "output_tokens": 2_000,
            },
            {
                "kind": "PLANNER_RESPONSE",
                "step_index": 3,
                "model": "gemini-flash-worker-agy",
                "input_tokens": 200_000,
                "cache_read_tokens": 0,
                "output_tokens": 20_000,
            },
            {
                "kind": "PLANNER_RESPONSE",
                "step_index": 4,
                "model": "claude-sonnet-5-5",
                "input_tokens": 50_000,
                "cache_read_tokens": 150_000,
                "output_tokens": 10_000,
            },
        ],
    )
    assert res["estimated_cost_usd"] == pytest.approx(1.16)
    by_key = {(item["model"], item["role"]): item for item in res["model_breakdown"]}
    assert by_key[("gemini-4-neon", "planner")]["estimated_cost_usd"] == pytest.approx(0.45)
    assert by_key[("gemini-4-neon", "compaction")]["estimated_cost_usd"] == pytest.approx(0.045)
    assert by_key[("gemini-4-hydrogen", "executor")]["estimated_cost_usd"] == pytest.approx(0.45)
    assert by_key[("claude-sonnet-5-5", "executor")]["estimated_cost_usd"] == pytest.approx(0.215)
    # Invariant: sum(model_breakdown.input_tokens) == ACP inclusive input_tokens
    assert sum(item["input_tokens"] for item in res["model_breakdown"]) == 600_000


def test_pricing_reconciliation_captures_missing_cache_write_only_once(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_pricing._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_models._paths, "ADMIN_DATA", tmp_path)

    res = agy_pricing.calculate_run_cost(
        model="claude-opus-5-5",
        usage={
            "input_tokens": 300_000,
            "cache_read_tokens": 100_000,
            "cache_write_tokens": 100_000,
            "output_tokens": 10_000,
        },
        step_usages=[
            {
                "kind": "PLANNER_RESPONSE",
                "step_index": 1,
                "model": "claude-opus-5-5",
                "input_tokens": 100_000,
                "cache_read_tokens": 100_000,
                "output_tokens": 10_000,
            },
        ],
    )
    # Step 1: 0.1*4.0 + 0.1*0.2 + 0.01*20.0 = 0.62
    # Residual missing cache_write (100k): 0.1*5.0 = 0.50 -> Total = 1.12
    assert res["estimated_cost_usd"] == pytest.approx(1.12)
    assert res["model_breakdown"][0]["cache_write_tokens"] == 100_000
    assert res["model_breakdown"][0]["input_tokens"] == 300_000
    assert res["model_breakdown"][0]["calls"] == 1


def test_external_user_pricing_json_and_config_overrides_hot_reload(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_pricing._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_models._paths, "ADMIN_DATA", tmp_path)

    # 1. External <ADMIN_DATA>/agy_pricing.json adds a brand-new model & alias without touching source code
    (tmp_path / "agy_pricing.json").write_text(
        json.dumps({
            "internal_aliases": {"future-worker-agy": "gemini-5-alpha"},
            "models": {
                "gemini-5-alpha": {
                    "display_name": "Gemini 5 Alpha",
                    "rates": {"input": 10.0, "cache_read": 1.0, "cache_write": 10.0, "output": 50.0},
                }
            },
        }),
        encoding="utf-8",
    )
    ext = agy_pricing.calculate_run_cost(
        model="future-worker-agy",
        usage={"input_tokens": 1_000_000, "cache_read_tokens": 0, "output_tokens": 100_000},
    )
    assert ext["estimated_cost_usd"] == pytest.approx(15.0)
    assert ext["model_breakdown"][0]["model"] == "gemini-5-alpha"
    assert ext["model_breakdown"][0]["display_name"] == "Gemini 5 Alpha"

    # 2. agy_models pricing_overrides overrides even external/bundled rates immediately on patch
    agy_models.patch_user_config(
        pricing_overrides={
            "gemini-5-alpha": {
                "input": 2.0,
                "cache_read": 0.2,
                "cache_write": 2.0,
                "output": 4.0,
            }
        }
    )
    overridden = agy_pricing.calculate_run_cost(
        model="future-worker-agy",
        usage={"input_tokens": 1_000_000, "cache_read_tokens": 0, "output_tokens": 100_000},
    )
    assert overridden["estimated_cost_usd"] == pytest.approx(2.4)
    assert overridden["model_breakdown"][0]["pricing_source"] == "override"


def test_pricing_subagent_steps_preserve_parent_residual_and_breakdown(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_pricing._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_models._paths, "ADMIN_DATA", tmp_path)

    # Parent ACP had 100k uncached + 100k cache_read + 50k un-flushed cache_write,
    # while subagent added 200k uncached + 300k cache_read + 20k output on gemini-3.8-flash.
    res = agy_pricing.calculate_run_cost(
        model="claude-opus-5-5",
        usage={
            "input_tokens": 750_000,  # 250k parent (inc 50k cw) + 500k subagent
            "cache_read_tokens": 400_000,
            "cache_write_tokens": 50_000,
            "output_tokens": 30_000,
            "model_calls": 3,
        },
        step_usages=[
            {
                "kind": "PLANNER_RESPONSE",
                "step_index": 1,
                "model": "claude-opus-5-5",
                "input_tokens": 100_000,
                "cache_read_tokens": 100_000,
                "output_tokens": 10_000,
            },
            {
                "role": "subagent",
                "kind": "PLANNER_RESPONSE",
                "step_index": 1,
                "model": "gemini-3.8-flash",
                "input_tokens": 200_000,
                "cache_read_tokens": 300_000,
                "output_tokens": 20_000,
            },
        ],
    )
    by_key = {(item["model"], item["role"]): item for item in res["model_breakdown"]}
    assert set(by_key) == {("claude-opus-5-5", "model"), ("gemini-3.8-flash", "subagent")}
    parent_bucket = by_key[("claude-opus-5-5", "model")]
    sub_bucket = by_key[("gemini-3.8-flash", "subagent")]
    # Missing cache_write (50k) reconciles strictly into parent bucket, not subagent's model.
    assert parent_bucket["calls"] == 1
    assert parent_bucket["cache_write_tokens"] == 50_000
    assert parent_bucket["input_tokens"] == 250_000
    assert sub_bucket["calls"] == 1
    assert sub_bucket["input_tokens"] == 500_000
    assert sub_bucket["cache_read_tokens"] == 300_000
    assert sub_bucket["output_tokens"] == 20_000
    assert sum(item["input_tokens"] for item in res["model_breakdown"]) == 750_000

    # When parent has ACP tokens/calls without parent transcript steps, residual preserves parent calls.
    no_parent_steps = agy_pricing.calculate_run_cost(
        model="gemini-4-neon",
        usage={
            "input_tokens": 300_000,
            "cache_read_tokens": 100_000,
            "output_tokens": 15_000,
            "model_calls": 4,
        },
        step_usages=[
            {
                "role": "subagent",
                "kind": "PLANNER_RESPONSE",
                "step_index": 1,
                "model": "gemini-3.8-flash",
                "input_tokens": 100_000,
                "cache_read_tokens": 50_000,
                "output_tokens": 5_000,
            },
            {
                "role": "subagent",
                "kind": "PLANNER_RESPONSE",
                "step_index": 2,
                "model": "gemini-3.8-flash",
                "input_tokens": 50_000,
                "cache_read_tokens": 50_000,
                "output_tokens": 5_000,
            },
        ],
    )
    by_key_2 = {(item["model"], item["role"]): item for item in no_parent_steps["model_breakdown"]}
    assert by_key_2[("gemini-4-neon", "model")]["calls"] == 2
    assert by_key_2[("gemini-3.8-flash", "subagent")]["calls"] == 2


def test_calculate_run_cost_time_slices_cross_midnight_and_conserves_totals(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_pricing._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_models._paths, "ADMIN_DATA", tmp_path)

    # Default include_slices=False keeps historical dict shape unchanged.
    plain = agy_pricing.calculate_run_cost(
        model="gemini-3.8-flash",
        usage={"input_tokens": 1000, "output_tokens": 100, "model_calls": 1},
    )
    assert "model_slices" not in plain

    steps = [
        # Undated initial step merges into earliest timed bucket (23:45).
        {
            "kind": "PLANNER_RESPONSE",
            "step_index": 0,
            "model": "gemini-3.8-flash",
            "input_tokens": 10_000,
            "cache_read_tokens": 0,
            "output_tokens": 500,
        },
        {
            "kind": "PLANNER_RESPONSE",
            "step_index": 1,
            "model": "gemini-3.8-flash",
            "input_tokens": 20_000,
            "cache_read_tokens": 10_000,
            "output_tokens": 1_000,
            "created_at": "2026-11-29T23:55:10Z",
        },
        {
            "kind": "PLANNER_RESPONSE",
            "step_index": 2,
            "model": "gemini-3.8-flash",
            "input_tokens": 30_000,
            "cache_read_tokens": 20_000,
            "output_tokens": 1_500,
            "created_at": "2026-11-30T00:04:15+00:00",
        },
        {
            "role": "subagent",
            "kind": "PLANNER_RESPONSE",
            "step_index": 1,
            "model": "claude-sonnet-5-5",
            "input_tokens": 40_000,
            "cache_read_tokens": 0,
            "output_tokens": 2_000,
            "created_at": "2026-11-30T08:20:05+08:00",  # -> 00:20:05Z -> 00:15:00Z bucket
        },
    ]
    res = agy_pricing.calculate_run_cost(
        model="gemini-3.8-flash",
        usage={
            "input_tokens": 140_000,  # +10k uncached residual on parent
            "cache_read_tokens": 30_000,
            "output_tokens": 5_000,
            "model_calls": 4,
        },
        step_usages=steps,
        include_slices=True,
    )
    slices = res["model_slices"]
    by_slice = {(s["bucket_at"], s["model"], s["role"]): s for s in slices}
    assert set(by_slice) == {
        ("2026-11-29T23:45:00+00:00", "gemini-3.8-flash", "model"),
        ("2026-11-30T00:00:00+00:00", "gemini-3.8-flash", "model"),
        ("2026-11-30T00:15:00+00:00", "claude-sonnet-5-5", "subagent"),
        ("2026-11-30T00:15:00+00:00", "gemini-3.8-flash", "model"),  # residual attached to latest step bucket
    }
    assert by_slice[("2026-11-29T23:45:00+00:00", "gemini-3.8-flash", "model")]["calls"] == 2
    assert by_slice[("2026-11-29T23:45:00+00:00", "gemini-3.8-flash", "model")]["input_tokens"] == 40_000
    assert by_slice[("2026-11-30T00:00:00+00:00", "gemini-3.8-flash", "model")]["input_tokens"] == 50_000
    assert by_slice[("2026-11-30T00:15:00+00:00", "gemini-3.8-flash", "model")]["input_tokens"] == 10_000
    assert by_slice[("2026-11-30T00:15:00+00:00", "gemini-3.8-flash", "model")]["calls"] == 0
    assert by_slice[("2026-11-30T00:15:00+00:00", "claude-sonnet-5-5", "subagent")]["input_tokens"] == 40_000

    for field in ("calls", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "thinking_tokens"):
        assert sum(s[field] for s in slices) == sum(b[field] for b in res["model_breakdown"])
    assert sum(s["estimated_cost_usd"] for s in slices) == pytest.approx(res["estimated_cost_usd"], abs=1e-5)


def test_actual_model_tracking_and_mismatch_detection(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_pricing._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_models._paths, "ADMIN_DATA", tmp_path)

    # Gray routing: requested gemini-4-hydrogen-high, 2 calls went to tiered-high (M530), 1 to regular (M525)
    gray = agy_pricing.calculate_run_cost(
        model="gemini-4-hydrogen-high",
        requested_effort="high",
        usage={"input_tokens": 120_000, "cache_read_tokens": 60_000, "output_tokens": 3_000, "model_calls": 3},
        step_usages=[
            {
                "kind": "PLANNER_RESPONSE",
                "step_index": 1,
                "model": "gemini-4-hydrogen-tiered-high",
                "model_enum": "MODEL_PLACEHOLDER_M530",
                "input_tokens": 20_000,
                "cache_read_tokens": 20_000,
                "output_tokens": 1_000,
            },
            {
                "kind": "PLANNER_RESPONSE",
                "step_index": 3,
                "model": "gemini-4-hydrogen-tiered-high",
                "model_enum": "MODEL_PLACEHOLDER_M530",
                "input_tokens": 20_000,
                "cache_read_tokens": 20_000,
                "output_tokens": 1_000,
            },
            {
                "kind": "PLANNER_RESPONSE",
                "step_index": 5,
                "model": "gemini-4-hydrogen-high",
                "model_enum": "MODEL_PLACEHOLDER_M525",
                "input_tokens": 20_000,
                "cache_read_tokens": 20_000,
                "output_tokens": 1_000,
            },
        ],
    )
    assert gray["actual_model"] == "gemini-4-hydrogen-tiered-high"
    assert gray["actual_model_enum"] == "MODEL_PLACEHOLDER_M530"
    by_actual = {(a["model"], a["model_enum"], a["role"]): a for a in gray["actual_models"]}
    assert by_actual[("gemini-4-hydrogen-tiered-high", "MODEL_PLACEHOLDER_M530", "model")]["calls"] == 2
    assert by_actual[("gemini-4-hydrogen-tiered-high", "MODEL_PLACEHOLDER_M530", "model")]["matches_requested"] is False
    assert by_actual[("gemini-4-hydrogen-high", "MODEL_PLACEHOLDER_M525", "model")]["calls"] == 1
    assert by_actual[("gemini-4-hydrogen-high", "MODEL_PLACEHOLDER_M525", "model")]["matches_requested"] is True

    # Effort mismatch: requested gemini-4-hydrogen (effort=high), actually ran medium
    eff_mismatch = agy_pricing.calculate_run_cost(
        model="gemini-4-hydrogen",
        requested_effort="high",
        usage={"input_tokens": 10_000, "output_tokens": 500, "model_calls": 1},
        step_usages=[
            {
                "kind": "PLANNER_RESPONSE",
                "step_index": 1,
                "model": "gemini-4-hydrogen-medium",
                "input_tokens": 10_000,
                "output_tokens": 500,
            },
        ],
    )
    assert eff_mismatch["actual_models"][0]["matches_requested"] is False

    # Orchestrator: gemini-flash-worker-agy matches hydrogen executor, while tiered-high is mismatched
    orch = agy_pricing.calculate_run_cost(
        model="gemini-pro-orchestrator-neon",
        orchestrator_planner="gemini-4-neon-high",
        orchestrator_executor="gemini-4-hydrogen-high",
        usage={"input_tokens": 60_000, "output_tokens": 3_000, "model_calls": 3},
        step_usages=[
            {
                "kind": "PLANNER_RESPONSE",
                "step_index": 1,
                "model": "gemini-pro-orchestrator-neon",
                "model_enum": "MODEL_PLACEHOLDER_M537",
                "input_tokens": 20_000,
                "output_tokens": 1_000,
            },
            {
                "kind": "PLANNER_RESPONSE",
                "step_index": 2,
                "model": "gemini-flash-worker-agy",
                "model_enum": "MODEL_PLACEHOLDER_M669",
                "input_tokens": 20_000,
                "output_tokens": 1_000,
            },
            {
                "kind": "PLANNER_RESPONSE",
                "step_index": 3,
                "model": "gemini-4-hydrogen-tiered-high",
                "model_enum": "MODEL_PLACEHOLDER_M530",
                "input_tokens": 20_000,
                "output_tokens": 1_000,
            },
        ],
    )
    orch_by_actual = {(a["model"], a["role"]): a for a in orch["actual_models"]}
    assert orch_by_actual[("gemini-pro-orchestrator-neon", "planner")]["matches_requested"] is True
    assert orch_by_actual[("gemini-flash-worker-agy", "executor")]["matches_requested"] is True
    assert orch_by_actual[("gemini-4-hydrogen-tiered-high", "executor")]["matches_requested"] is False


def test_gemini_4_helium_alias_uses_helium_catalog_rates(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_pricing._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_models._paths, "ADMIN_DATA", tmp_path)

    for variant in ("gemini-4-helium", "gemini-4-helium-high", "gemini-4-helium-xhigh"):
        rates = agy_pricing.resolve_model_rates(variant, run_date=date(2026, 12, 20))
        assert rates.model == "gemini-helium"
        assert rates.display_name == "Gemini Helium"
        assert rates.pricing_source == "catalog"
        assert rates.standard.input == pytest.approx(1.5)
        assert rates.standard.cache_read == pytest.approx(0.075)
        assert rates.standard.cache_write == pytest.approx(1.5)
        assert rates.standard.output == pytest.approx(7.5)

    res = agy_pricing.calculate_run_cost(
        model="gemini-helium-high",
        usage={
            "input_tokens": 785_743,
            "cache_read_tokens": 519_305,
            "output_tokens": 474,
            "model_calls": 1,
        },
        step_usages=[
            {
                "kind": "PLANNER_RESPONSE",
                "step_index": 1,
                "model": "gemini-4-helium",
                "input_tokens": 266_438,
                "cache_read_tokens": 519_305,
                "output_tokens": 474,
            },
        ],
        run_date=date(2026, 12, 20),
    )
    assert res["estimated_cost_usd"] == pytest.approx(0.44216, abs=1e-6)
    assert len(res["model_breakdown"]) == 1
    item = res["model_breakdown"][0]
    assert item["model"] == "gemini-helium"
    assert item["display_name"] == "Gemini Helium"
    assert item["pricing_source"] == "catalog"

