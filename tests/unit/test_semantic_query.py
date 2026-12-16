"""Unit & security tests for SemanticQuery DSL compiler, mixed-unit safety, and multi-turn QueryPatch."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.ai import groq_gateway
from app.services.routing import intent_router_model
from app.services.routing.intent_router import AnalyticsSpec, TimePeriod
from app.services.routing.query_orchestrator import (
    _sanitize_filter_grounding,
    analytics_schema,
    compile_analytics_spec,
)
from app.services.tally.semantic_query import (
    QueryPatch,
    SemanticFilter,
    SemanticQuery,
    apply_query_patch,
    compile_semantic_query,
)


def test_router_payload_stays_under_3000_groq_tokens_with_analytics_query():
    payload = intent_router_model.payload(
        "GST rate wise purchase breakup dikhao",
        {"recent_messages": [], "company_id": "c1", "today_date": "2026-12-14"},
    )
    est = groq_gateway.estimate(payload)
    assert est < 3000, f"Router payload estimated {est} tokens (>= 3000 limit)"


def test_compiler_binds_filters_and_blocks_sql_injection():
    evil = "TimeNet'; DROP TABLE fact_tally_vouchers; --"
    q = SemanticQuery(
        dataset="purchase_items",
        metrics=["total_spend", "voucher_count"],
        dimensions=["item_name"],
        filters=[SemanticFilter(field="party_name", op="eq", value=evil)],
        from_date="2026-10-01",
        to_date="2026-12-02",
        limit=10,
    )
    sql, params, dims, forced_unit = compile_semantic_query(q)
    assert "DROP TABLE" not in sql
    assert "; --" not in sql
    assert ":p_0" in sql
    assert params["p_0"] == evil.lower()
    assert "v.is_cancelled = FALSE" in sql
    assert "v.is_optional = FALSE" in sql
    assert "v.is_deleted = FALSE" in sql
    assert forced_unit is False
    assert dims == ["item_name"]


def test_mixed_unit_guard_forces_unit_dimension_when_querying_qty():
    q = SemanticQuery(
        dataset="purchase_items",
        metrics=["total_qty", "total_spend"],
        dimensions=["item_name"],
        order_by="total_qty",
    )
    sql, _, eff_dims, forced_unit = compile_semantic_query(q)
    assert forced_unit is True
    assert eff_dims == ["item_name", "unit"]
    assert "COALESCE(i.unit, s.base_unit) AS dim_unit" in sql


def test_invalid_metric_dimension_filter_rejected():
    with pytest.raises(ValidationError):
        SemanticQuery(dataset="stock_balances", metrics=["total_spend"], dimensions=["item_name"])
    with pytest.raises(ValidationError):
        SemanticQuery(dataset="vouchers", metrics=["total_amount"], dimensions=["gst_rate"])
    with pytest.raises(ValidationError):
        SemanticQuery(
            dataset="purchase_items",
            metrics=["total_spend"],
            order_by="total_qty",
        )
    with pytest.raises(ValidationError):
        SemanticFilter(field="party_name", op="in", value="TimeNet")
    with pytest.raises(ValidationError):
        SemanticFilter(field="is_supplier", op="eq", value="not_bool")


def test_multi_turn_apply_query_patch_chain():
    # Turn 1: Top purchased items by spend
    q1 = SemanticQuery(
        dataset="purchase_items",
        metrics=["total_spend", "total_qty", "voucher_count"],
        dimensions=["item_name"],
        order_by="total_spend",
        limit=10,
    )
    # Turn 2: "Aur pichhle mahine?" (server today = 2026-12-14 -> 2026-11-01..2026-11-30)
    q2 = apply_query_patch(
        q1,
        QueryPatch(set_time_period=TimePeriod(kind="previous_month", quote="pichhle mahine")),
        today_date="2026-12-14",
        message="Aur pichhle mahine?",
    )
    assert q2.from_date == "2026-11-01"
    assert q2.to_date == "2026-11-30"
    assert q2.dimensions == ["item_name"]

    # Turn 3: "Ab sirf TimeNet ka dikhao"
    q3 = apply_query_patch(
        q2,
        QueryPatch(add_or_replace_filters=[SemanticFilter(field="party_name", op="eq", value="TimeNet")]),
        today_date="2026-12-14",
        message="Ab sirf TimeNet ka dikhao",
    )
    assert q3.from_date == "2026-11-01"
    assert len(q3.filters) == 1 and q3.filters[0].value == "TimeNet"

    # Turn 4: Switch dimension to gst_rate and remove party filter
    q4 = apply_query_patch(
        q3,
        QueryPatch(set_dimensions=["gst_rate"], remove_filter_fields=["party_name"]),
        today_date="2026-12-14",
        message="GST rate wise breakup dikhao",
    )
    assert q4.dimensions == ["gst_rate"]
    assert q4.filters == []
    assert q4.from_date == "2026-11-01"


def test_filter_grounding_blocks_unmentioned_entity():
    q = SemanticQuery(
        dataset="purchase_items",
        metrics=["total_spend"],
        dimensions=["item_name"],
        filters=[SemanticFilter(field="party_name", op="eq", value="Secret Competitor")],
    )
    with pytest.raises(ValueError):
        _sanitize_filter_grounding(q, "Sabse zyada kharch kis item pe hua?", None)


def test_analytics_schema_strict_shape():
    schema = analytics_schema()
    assert schema["type"] == "object"
    assert set(schema["required"]) == {"action", "query", "patch", "clarification"}


def test_compile_analytics_spec_and_multi_turn_patch():
    q1 = compile_analytics_spec(
        AnalyticsSpec(
            op="query",
            dataset="purchase_items",
            metrics=["total_spend"],
            dimensions=["item_name"],
            order_by="nonexistent_col",
            limit=1,
        )
    )
    assert q1.order_by == "total_spend"
    assert q1.limit == 1

    # Turn 2 follow-up: Aur pichhle mahine?
    q2 = compile_analytics_spec(
        AnalyticsSpec(op="patch"),
        report_dates=[
            {"field": "from_date", "value": "2026-11-01"},
            {"field": "to_date", "value": "2026-11-30"},
        ],
        prior_query=q1,
    )
    assert q2.from_date == "2026-11-01"
    assert q2.to_date == "2026-11-30"
    assert q2.dimensions == ["item_name"]

    # Turn 3 follow-up: Ab sirf TimeNet ka dikhao
    q3 = compile_analytics_spec(
        AnalyticsSpec(op="patch", parties=["TimeNet"]),
        report_dates=[
            {"field": "from_date", "value": "2026-11-01"},
            {"field": "to_date", "value": "2026-11-30"},
        ],
        prior_query=q2,
    )
    assert len(q3.filters) == 1
    assert q3.filters[0].field == "party_name" and q3.filters[0].value == "TimeNet"

    # Top 3 suppliers with party_role='supplier' on purchase_items + multi-party compare
    q_top3 = compile_analytics_spec(
        AnalyticsSpec(
            op="query",
            dataset="purchase_items",
            metrics=["total_spend"],
            dimensions=["party_name"],
            party_role="supplier",
            limit=3,
        )
    )
    assert q_top3.filters[0].field == "is_supplier" and q_top3.filters[0].value == "true"

    q_cmp = compile_analytics_spec(
        AnalyticsSpec(
            op="query",
            dataset="purchase_items",
            metrics=["total_spend"],
            dimensions=["party_name"],
            parties=["TimeNet", "Sharma Traders"],
        )
    )
    assert q_cmp.filters[0].op == "in"
    assert q_cmp.filters[0].values == ["TimeNet", "Sharma Traders"]

    q_latest = SemanticQuery(
        dataset="purchase_items",
        metrics=["total_spend"],
        dimensions=["voucher_date", "party_name", "item_name"],
        order_by="voucher_date",
        order_dir="desc",
        limit=5,
    )
    sql_latest, _, _, _ = compile_semantic_query(q_latest)
    assert "ORDER BY dim_voucher_date DESC NULLS LAST, MAX(v.alter_id) DESC" in sql_latest
