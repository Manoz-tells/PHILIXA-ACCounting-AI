"""Integration tests executing SemanticQuery SQL against live synced Philixa Test PostgreSQL warehouse."""
from __future__ import annotations

import asyncio
from decimal import Decimal

from sqlalchemy import select

from app.database.session import AsyncSessionLocal
from app.models.tally import TallyReadCompany
from app.services.tally.semantic_query import SemanticFilter, SemanticQuery, execute_semantic_query


def test_semantic_query_execution_against_philixa_test_warehouse():
    asyncio.run(_verify_live_warehouse_queries())


async def _verify_live_warehouse_queries():
    async with AsyncSessionLocal() as db:
        company = await db.scalar(
            select(TallyReadCompany).where(
                TallyReadCompany.enabled.is_(True),
                TallyReadCompany.name == "Philixa Test",
            )
        )
        assert company is not None, "Philixa Test company missing in DB"
        org_id = company.organization_id
        comp_id = company.id

    # 1. Multi-supplier purchase spend comparison (`in` filter)
    q_compare = SemanticQuery(
        dataset="purchase_items",
        metrics=["total_spend", "voucher_count"],
        dimensions=["party_name"],
        filters=[SemanticFilter(field="party_name", op="in", values=["TimeNet", "Sharma Traders"])],
        order_by="total_spend",
    )
    r_compare = await execute_semantic_query(org_id, comp_id, q_compare, today_date="2026-12-14")
    assert r_compare["warehouse_ready"] is True
    by_party = {r["party_name"]: Decimal(r["total_spend"]) for r in r_compare["rows"]}
    assert by_party == {"TimeNet": Decimal("326100.00"), "Sharma Traders": Decimal("8750.00")}

    # 2. GST rate breakup
    q_gst = SemanticQuery(
        dataset="purchase_items",
        metrics=["total_spend", "net_tax_amount", "voucher_count"],
        dimensions=["gst_rate"],
        order_by="total_spend",
    )
    r_gst = await execute_semantic_query(org_id, comp_id, q_gst, today_date="2026-12-14")
    rates_seen = {r["gst_rate"] for r in r_gst["rows"]}
    assert "18" in rates_seen and "5" in rates_seen

    # 3. Stock valuation top 5 + mixed unit protection across all items
    q_stock = SemanticQuery(
        dataset="stock_balances",
        metrics=["closing_qty", "closing_value"],
        dimensions=["item_name"],
        order_by="closing_value",
        limit=5,
    )
    r_stock = await execute_semantic_query(org_id, comp_id, q_stock, today_date="2026-12-14")
    assert r_stock["forced_unit_split"] is True
    assert r_stock["rows"][0]["item_name"] == "Processor Intel Core i3-10100 (10th Gen)"
    assert Decimal(r_stock["rows"][0]["closing_value"]) == Decimal("119400.00")

    q_stock_all = SemanticQuery(
        dataset="stock_balances",
        metrics=["closing_qty", "closing_value"],
        dimensions=["item_name"],
        order_by="closing_value",
        limit=25,
    )
    r_stock_all = await execute_semantic_query(org_id, comp_id, q_stock_all, today_date="2026-12-14")
    assert r_stock_all["mixed_unit_split"] is True
    assert "closing_qty" not in r_stock_all["totals"]

    # 4. Supplier balances (`is_supplier='true'`)
    q_sup = SemanticQuery(
        dataset="ledger_balances",
        metrics=["closing_balance"],
        dimensions=["party_name"],
        filters=[SemanticFilter(field="is_supplier", op="eq", value="true")],
        order_by="closing_balance",
    )
    r_sup = await execute_semantic_query(org_id, comp_id, q_sup, today_date="2026-12-14")
    assert len(r_sup["rows"]) == 4

    # 5. Voucher type summary
    q_vch = SemanticQuery(
        dataset="vouchers",
        metrics=["total_amount", "voucher_count"],
        dimensions=["voucher_type"],
        order_by="total_amount",
    )
    r_vch = await execute_semantic_query(org_id, comp_id, q_vch, today_date="2026-12-14")
    vtypes = {r["voucher_type"]: int(r["voucher_count"]) for r in r_vch["rows"]}
    assert vtypes.get("Purchase") == 25

    # 6. pg_trgm typo resolution ("Sarma Traders" -> "Sharma Traders")
    q_typo = SemanticQuery(
        dataset="purchase_items",
        metrics=["total_spend"],
        dimensions=["item_name"],
        filters=[SemanticFilter(field="party_name", op="eq", value="Sarma Traders")],
    )
    r_typo = await execute_semantic_query(org_id, comp_id, q_typo, today_date="2026-12-14")
    assert r_typo["needs_clarification"] is False
    assert r_typo["rows"][0]["item_name"] == "Cement"
    assert Decimal(r_typo["rows"][0]["total_spend"]) == Decimal("8750.00")

    # 7. Ambiguity clarification ("Goods" -> Goods18 & Goods5)
    q_ambig = SemanticQuery(
        dataset="purchase_items",
        metrics=["total_spend"],
        dimensions=["item_name"],
        filters=[SemanticFilter(field="item_name", op="eq", value="Goods")],
    )
    r_ambig = await execute_semantic_query(org_id, comp_id, q_ambig, today_date="2026-12-14")
    assert r_ambig["needs_clarification"] is True
    assert set(r_ambig["candidates"]) >= {"Philixa GST TEST Goods18", "Philixa GST TEST Goods5"}

    # 8. is_supplier filter directly on purchase_items (Top 3 suppliers)
    q_top3_sup = SemanticQuery(
        dataset="purchase_items",
        metrics=["total_spend"],
        dimensions=["party_name"],
        filters=[SemanticFilter(field="is_supplier", op="eq", value="true")],
        order_by="total_spend",
        limit=3,
    )
    r_top3 = await execute_semantic_query(org_id, comp_id, q_top3_sup, today_date="2026-12-14")
    assert len(r_top3["rows"]) == 3
    assert r_top3["rows"][0]["party_name"] == "TimeNet"
    assert Decimal(r_top3["rows"][0]["total_spend"]) == Decimal("326100.00")

    # 9. Cross-field entity auto-correction (item_name='TimeNet' -> party_name='TimeNet')
    q_cross = SemanticQuery(
        dataset="purchase_items",
        metrics=["total_spend"],
        dimensions=["item_name"],
        filters=[SemanticFilter(field="item_name", op="eq", value="TimeNet")],
        from_date="2026-11-01",
        to_date="2026-11-30",
        limit=25,
    )
    r_cross = await execute_semantic_query(org_id, comp_id, q_cross, today_date="2026-12-14")
    assert len(r_cross["rows"]) == 6
    assert Decimal(r_cross["totals"]["total_spend"]) == Decimal("326100.00")

    # 10. Chronological latest purchase (voucher_date DESC, MAX(alter_id) DESC)
    q_latest = SemanticQuery(
        dataset="purchase_items",
        metrics=["total_spend", "total_qty"],
        dimensions=["voucher_date", "party_name", "item_name"],
        order_by="voucher_date",
        order_dir="desc",
        limit=5,
    )
    r_latest = await execute_semantic_query(org_id, comp_id, q_latest, today_date="2026-12-15")
    assert r_latest["rows"][0]["voucher_date"] == "2026-11-02"
    assert r_latest["rows"][0]["party_name"] == "Philixa GST TEST Supplier Local"
    assert r_latest["rows"][0]["item_name"] == "Philixa GST TEST Goods18"

    # 11. Company GST Profile (Phase 1 + Phase 2 live verification)
    q_co = SemanticQuery(
        dataset="company_profile",
        metrics=["voucher_count"],
        dimensions=["is_gst_on", "gstin", "state", "books_from"],
    )
    r_co = await execute_semantic_query(org_id, comp_id, q_co, today_date="2026-12-17")
    assert r_co["warehouse_ready"] is True
    assert r_co["rows"][0]["is_gst_on"] == "Yes"
    assert r_co["rows"][0]["gstin"] == "06ABCPE1234F1ZF"
    assert r_co["rows"][0]["state"] == "Haryana"

    # 12. Ledger GSTIN / State / GST Reg Type + Fuzzy plural match ("Suppliers")
    q_led_meta = SemanticQuery(
        dataset="ledger_balances",
        metrics=["closing_balance"],
        dimensions=["party_name", "gstin", "state", "gst_registration_type"],
        filters=[SemanticFilter(field="party_name", op="eq", value="Philixa GST TEST Suppliers Local")],
    )
    r_led_meta = await execute_semantic_query(org_id, comp_id, q_led_meta, today_date="2026-12-17")
    assert r_led_meta["needs_clarification"] is False
    assert r_led_meta["rows"][0]["party_name"] == "Philixa GST TEST Supplier Local"
    assert r_led_meta["rows"][0]["gstin"] == "06ABCPF1234G1ZC"
    assert r_led_meta["rows"][0]["state"] == "Haryana"
    assert r_led_meta["rows"][0]["gst_registration_type"] == "Regular"

    # 13. Nested group_lineage + fuzzy group typo resolution ("sundry creditor" / "current liabilities")
    q_grp_typo = SemanticQuery(
        dataset="ledger_balances",
        metrics=["closing_balance"],
        dimensions=["party_name"],
        filters=[SemanticFilter(field="ledger_group", op="eq", value="sundry creditor")],
        limit=25,
    )
    r_grp_typo = await execute_semantic_query(org_id, comp_id, q_grp_typo, today_date="2026-12-17")
    assert len(r_grp_typo["rows"]) == 4

    q_grp_parent = SemanticQuery(
        dataset="ledger_balances",
        metrics=["closing_balance"],
        dimensions=["party_name"],
        filters=[SemanticFilter(field="ledger_group", op="eq", value="Current Liabilities")],
        limit=25,
    )
    r_grp_parent = await execute_semantic_query(org_id, comp_id, q_grp_parent, today_date="2026-12-17")
    assert len(r_grp_parent["rows"]) >= 4
