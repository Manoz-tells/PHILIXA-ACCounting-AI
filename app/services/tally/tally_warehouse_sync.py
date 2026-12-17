"""Incremental AlterID Tally sync, XML normalizers, PostgreSQL warehouse ETL, and RLS analytics sessions."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import case, delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tally import TallyReadCompany, TallySnapshot
from app.models.tally_warehouse import (
    DimTallyLedger,
    DimTallyStockItem,
    FactTallyVoucher,
    FactTallyVoucherInventory,
    FactTallyVoucherLedger,
    TallySyncWatermark,
)
from app.services.tally.tally_connector import TallyError, name, value

logger = logging.getLogger(__name__)

WAREHOUSE_PAGE_SIZE = 100
WAREHOUSE_MAX_PAGE_BYTES = 250_000
WAREHOUSE_MAX_PAGES = 1000
RECONCILE_INTERVAL = timedelta(minutes=15)
IST = ZoneInfo("Asia/Kolkata")

_QTY_UNIT_RE = re.compile(r"^\s*([+-]?[\d,]+(?:\.\d+)?)\s*(.*?)\s*$")
_NUM_RE = re.compile(r"([+-]?[\d,]+(?:\.\d+)?)")
_DAYS_RE = re.compile(r"^\s*(\d+)\s*days?\s*$", re.IGNORECASE)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _today_ist() -> str:
    return datetime.now(IST).date().isoformat()


@asynccontextmanager
async def analytics_session(
    organization_id: str,
    company_id: str,
    *,
    db: AsyncSession | None = None,
):
    """Yield a tenant-scoped read-only session enforced by philixa_analytics_ro + FORCE RLS."""
    if not isinstance(organization_id, str) or not organization_id.strip():
        raise ValueError("organization_id is required for analytics_session")
    if not isinstance(company_id, str) or not company_id.strip():
        raise ValueError("company_id is required for analytics_session")

    org = organization_id.strip()
    comp = company_id.strip()

    if db is None:
        from app.database.session import AsyncSessionLocal

        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(text("SET LOCAL TRANSACTION READ ONLY"))
                await session.execute(text("SET LOCAL ROLE philixa_analytics_ro"))
                await session.execute(
                    text("SELECT set_config('app.org_id', :org_id, true), set_config('app.company_id', :comp_id, true)"),
                    {"org_id": org, "comp_id": comp},
                )
                yield session
        return

    tx_cm = db.begin_nested() if db.in_transaction() else db.begin()
    async with tx_cm:
        await db.execute(text("SET LOCAL ROLE philixa_analytics_ro"))
        await db.execute(
            text("SELECT set_config('app.org_id', :org_id, true), set_config('app.company_id', :comp_id, true)"),
            {"org_id": org, "comp_id": comp},
        )
        try:
            yield db
        finally:
            # If the nested block succeeded cleanly, restore the session role/GUCs for the caller.
            if db.is_active:
                try:
                    await db.execute(
                        text("SELECT set_config('app.org_id', '', true), set_config('app.company_id', '', true)")
                    )
                    await db.execute(text("RESET ROLE"))
                except Exception:
                    pass


def _parse_int(raw: str | None, default: int = 0) -> int:
    text_val = (raw or "").strip().replace(",", "")
    if not text_val:
        return default
    try:
        return int(Decimal(text_val))
    except (InvalidOperation, ValueError):
        return default


def _parse_optional_int(raw: str | None) -> int | None:
    text_val = (raw or "").strip().replace(",", "")
    if not text_val:
        return None
    try:
        return int(Decimal(text_val))
    except (InvalidOperation, ValueError):
        return None


def _parse_decimal_safe(raw: str | None, default: Decimal = Decimal("0.00")) -> Decimal:
    text_val = (raw or "").strip().replace(",", "")
    if not text_val:
        return default
    try:
        val = Decimal(text_val)
        if not val.is_finite():
            return default
        return val
    except (InvalidOperation, ValueError):
        return default


def _parse_tally_date(raw: str | None) -> date | None:
    text_val = (raw or "").strip()
    if not text_val:
        return None
    if len(text_val) == 8 and text_val.isdigit():
        try:
            return datetime.strptime(text_val, "%Y%m%d").date()
        except ValueError:
            return None
    try:
        return date.fromisoformat(text_val[:10])
    except ValueError:
        return None


def _parse_qty_unit(raw: str | None, fallback_unit: str | None = None) -> tuple[Decimal, str | None]:
    text_val = (raw or "").strip()
    if not text_val:
        return Decimal("0"), fallback_unit
    match = _QTY_UNIT_RE.match(text_val)
    if not match:
        return Decimal("0"), fallback_unit
    qty = _parse_decimal_safe(match.group(1), Decimal("0"))
    unit = match.group(2).strip() or fallback_unit
    return qty, (unit or None)


def _parse_rate(raw: str | None) -> tuple[Decimal, str | None]:
    text_val = (raw or "").strip()
    if not text_val:
        return Decimal("0"), None
    rate_part, sep, unit_part = text_val.partition("/")
    rate = _parse_decimal_safe(rate_part, Decimal("0"))
    unit = unit_part.strip() if sep else None
    return rate, (unit or None)


def _node_int(node: Any, *tags: str, default: int = 0) -> int:
    for tag_name in tags:
        raw = value(node, tag_name)
        if raw:
            return _parse_int(raw, default=default)
    return default


def _node_optional_int(node: Any, *tags: str) -> int | None:
    for tag_name in tags:
        raw = value(node, tag_name)
        if raw:
            parsed = _parse_optional_int(raw)
            if parsed is not None:
                return parsed
    return None


def build_group_ancestry(group_nodes: list[Any]) -> dict[str, set[str]]:
    """Map lowercased Tally Group name -> set of lowercased ancestor group names (including itself)."""
    parent_map: dict[str, str] = {}
    for g in group_nodes:
        g_name = name(g).strip()
        if not g_name:
            continue
        parent = value(g, "PARENT").strip()
        parent_map[g_name.casefold()] = parent.casefold() if parent else ""

    ancestry: dict[str, set[str]] = {}
    for group_key in parent_map:
        seen: set[str] = set()
        curr = group_key
        while curr and curr not in seen:
            seen.add(curr)
            curr = parent_map.get(curr, "")
        ancestry[group_key] = seen
    return ancestry


def _format_group_lineage(parent_group: str | None, group_ancestry: dict[str, set[str]]) -> str | None:
    if not parent_group or not parent_group.strip():
        return None
    p_key = parent_group.strip().casefold()
    lineage = {p_key} | group_ancestry.get(p_key, set())
    clean = sorted(part.strip() for part in lineage if part and part.strip())
    if not clean:
        return None
    return "|" + "|".join(clean) + "|"


def _classify_party_group(parent_group: str | None, group_ancestry: dict[str, set[str]]) -> tuple[bool, bool]:
    if not parent_group:
        return False, False
    p_key = parent_group.strip().casefold()
    lineage = {p_key} | group_ancestry.get(p_key, set())
    return ("sundry creditors" in lineage, "sundry debtors" in lineage)


def _extract_ledger_gstin(node: Any) -> str | None:
    direct = value(node, "PHILIXALEDGERGSTIN") or value(node, "PARTYGSTIN") or value(node, "GSTIN")
    if direct:
        return direct.strip()[:32]
    reg_entries = node.findall("LEDGSTREGDETAILS.LIST")
    for entry in reversed(reg_entries):
        gstin = value(entry, "GSTIN")
        if gstin:
            return gstin.strip()[:32]
    return None


def _extract_ledger_state(node: Any) -> str | None:
    direct = (
        value(node, "PHILIXALEDGERSTATE")
        or value(node, "LEDSTATENAME")
        or value(node, "PRIORSTATENAME")
        or value(node, "STATENAME")
    )
    if direct:
        return direct.strip()[:100]
    for list_tag, child_tag in (("LEDGSTREGDETAILS.LIST", "STATE"), ("LEDMAILINGDETAILS.LIST", "STATE")):
        for entry in reversed(node.findall(list_tag)):
            st = value(entry, child_tag)
            if st:
                return st.strip()[:100]
    return None


def _extract_ledger_gst_reg_type(node: Any) -> str | None:
    direct_comp = value(node, "PHILIXALEDGERGSTTYPE")
    if direct_comp:
        return direct_comp.strip()[:64]
    for entry in reversed(node.findall("LEDGSTREGDETAILS.LIST")):
        reg = value(entry, "GSTREGISTRATIONTYPE")
        if reg:
            return reg.strip()[:64]
    direct = value(node, "GSTREGISTRATIONTYPE")
    return direct.strip()[:64] if direct else None


def normalize_ledger_xml(node: Any, group_ancestry: dict[str, set[str]] | None = None) -> dict[str, Any] | None:
    guid = value(node, "GUID")
    ledger_name = name(node).strip()
    if not guid or not ledger_name:
        return None
    parent_group = value(node, "PARENT").strip() or None
    ancestry = group_ancestry or {}
    is_supplier, is_customer = _classify_party_group(parent_group, ancestry)
    raw_bal = value(node, "PHILIXACLOSINGBAL") or value(node, "CLOSINGBALANCE")
    bal_match = _NUM_RE.search(raw_bal.replace(",", "")) if raw_bal else None
    closing_bal = (
        _parse_decimal_safe(bal_match.group(1), Decimal("0.00")).quantize(Decimal("0.01"))
        if bal_match
        else Decimal("0.00")
    )
    return {
        "guid": guid[:250],
        "master_id": _node_optional_int(node, "PHILIXAMASTERID", "MASTERID"),
        "alter_id": _node_int(node, "PHILIXAALTERID", "ALTERID", default=0),
        "name": ledger_name[:255],
        "parent_group": parent_group[:255] if parent_group else None,
        "group_lineage": _format_group_lineage(parent_group, ancestry),
        "gstin": _extract_ledger_gstin(node),
        "gst_registration_type": _extract_ledger_gst_reg_type(node),
        "state": _extract_ledger_state(node),
        "closing_balance": str(closing_bal),
        "is_supplier": is_supplier,
        "is_customer": is_customer,
    }


def _extract_rate_details_gst(container: Any) -> Decimal | None:
    if container is None:
        return None
    rate_nodes = container.findall(".//RATEDETAILS.LIST")
    if not rate_nodes:
        return None
    igst: Decimal | None = None
    cgst: Decimal | None = None
    sgst: Decimal | None = None
    for rn in rate_nodes:
        head = value(rn, "GSTRATEDUTYHEAD").casefold()
        rate_val = _parse_decimal_safe(value(rn, "GSTRATE"), Decimal("-1"))
        if rate_val < 0:
            continue
        if "igst" in head or "integrated" in head:
            igst = rate_val
        elif "cgst" in head or "central" in head:
            cgst = rate_val
        elif "sgst" in head or "state" in head:
            sgst = rate_val
    if igst is not None:
        return igst.quantize(Decimal("0.01"))
    if cgst is not None and sgst is not None:
        return (cgst + sgst).quantize(Decimal("0.01"))
    return None


def _extract_item_hsn_gst(node: Any) -> tuple[str | None, Decimal | None]:
    hsn: str | None = None
    eff_hsn = value(node, "PHILIXAEFFECTIVEHSN")
    if eff_hsn:
        hsn = eff_hsn.strip()[:32]

    if not hsn:
        hsn_nodes = node.findall("HSNDETAILS.LIST")
        for hn in reversed(hsn_nodes):
            code = value(hn, "HSNCODE") or value(hn, "HSN")
            if code:
                hsn = code.strip()[:32]
                break

    gst_rate: Decimal | None = None
    eff_rate_raw = value(node, "PHILIXAEFFECTIVERATE")
    if eff_rate_raw:
        eff_rate = _parse_decimal_safe(eff_rate_raw, Decimal("-1"))
        if eff_rate >= 0:
            gst_rate = eff_rate.quantize(Decimal("0.01"))

    gst_nodes = node.findall("GSTDETAILS.LIST")
    for gn in reversed(gst_nodes):
        if not hsn:
            code = value(gn, "HSNCODE") or value(gn, "HSN")
            if code:
                hsn = code.strip()[:32]
        if gst_rate is None:
            extracted = _extract_rate_details_gst(gn)
            if extracted is not None:
                gst_rate = extracted
        if hsn and gst_rate is not None:
            break
    if not hsn:
        direct_hsn = value(node, "HSNCODE")
        if direct_hsn:
            hsn = direct_hsn.strip()[:32]
    return hsn, gst_rate


def _extract_hsn_src_hint(node: Any) -> str:
    for hn in reversed(node.findall("HSNDETAILS.LIST")):
        src = value(hn, "SRCOFHSNDETAILS")
        if src:
            return src.casefold()
    return ""


def _extract_item_hsn_gst_with_hierarchy(
    node: Any,
    stock_group_map: dict[str, Any] | None = None,
    company_node: Any = None,
) -> tuple[str | None, Decimal | None, str | None]:
    hsn, gst_rate = _extract_item_hsn_gst(node)
    hsn_source: str | None = "item" if hsn else None
    src_hint = _extract_hsn_src_hint(node)
    skip_groups = "company" in src_hint and "group" not in src_hint

    if (hsn is None or gst_rate is None) and stock_group_map and not skip_groups:
        curr = value(node, "PARENT").strip().casefold()
        seen: set[str] = set()
        while curr and curr not in seen and not curr.endswith("primary"):
            seen.add(curr)
            sg = stock_group_map.get(curr)
            if sg is None:
                break
            sg_hsn, sg_rate = _extract_item_hsn_gst(sg)
            if hsn is None and sg_hsn:
                hsn = sg_hsn
                hsn_source = "stock_group"
            if gst_rate is None and sg_rate is not None:
                gst_rate = sg_rate
            if hsn is not None and gst_rate is not None:
                break
            curr = value(sg, "PARENT").strip().casefold()

    if (hsn is None or gst_rate is None) and company_node is not None:
        co_hsn, co_rate = _extract_item_hsn_gst(company_node)
        if hsn is None and co_hsn:
            hsn = co_hsn
            hsn_source = "company"
        if gst_rate is None and co_rate is not None:
            gst_rate = co_rate

    return hsn, gst_rate, hsn_source


def normalize_stock_item_xml(
    node: Any,
    *,
    stock_group_map: dict[str, Any] | None = None,
    company_node: Any = None,
) -> dict[str, Any] | None:
    guid = value(node, "GUID")
    item_name = name(node).strip()
    if not guid or not item_name:
        return None
    base_unit = value(node, "BASEUNITS").strip() or None
    raw_qty = value(node, "PHILIXACLOSINGQTY") or value(node, "CLOSINGBALANCE")
    if value(node, "PHILIXACLOSINGQTY"):
        closing_qty = _parse_decimal_safe(raw_qty, Decimal("0")).quantize(Decimal("0.0001"))
    else:
        closing_qty, parsed_u = _parse_qty_unit(raw_qty, base_unit)
        closing_qty = closing_qty.quantize(Decimal("0.0001"))
        if not base_unit and parsed_u:
            base_unit = parsed_u

    raw_val = value(node, "PHILIXACLOSINGVALUE") or value(node, "CLOSINGVALUE")
    closing_value = _parse_decimal_safe(raw_val, Decimal("0.00")).quantize(Decimal("0.01"))
    hsn_code, gst_rate, hsn_source = _extract_item_hsn_gst_with_hierarchy(
        node, stock_group_map=stock_group_map, company_node=company_node
    )
    parent_group = value(node, "PARENT").strip() or None
    return {
        "guid": guid[:250],
        "master_id": _node_optional_int(node, "PHILIXAMASTERID", "MASTERID"),
        "alter_id": _node_int(node, "PHILIXAALTERID", "ALTERID", default=0),
        "name": item_name[:255],
        "parent_group": parent_group[:255] if parent_group else None,
        "base_unit": base_unit[:64] if base_unit else None,
        "hsn_code": hsn_code,
        "gst_rate": str(gst_rate) if gst_rate is not None else None,
        "hsn_source": hsn_source,
        "closing_qty": str(closing_qty),
        "closing_value": str(closing_value),
    }


def extract_company_gst_profile(catalog: dict[str, Any], company_name: str) -> dict[str, Any]:
    """Extract GST activation, company GSTIN(s) from named TaxUnits, state, country, and books_from."""
    companies = list(catalog.get("companies") or [])
    target_cf = (company_name or "").strip().casefold()
    company_node = next((c for c in companies if name(c).strip().casefold() == target_cf), None)
    if company_node is None and len(companies) == 1:
        company_node = companies[0]

    is_gst_on: bool | None = None
    company_state: str | None = None
    company_country: str | None = None
    books_from: date | None = None
    direct_co_gstin: str | None = None

    if company_node is not None:
        raw_gst_on = value(company_node, "ISGSTON").casefold()
        if raw_gst_on == "yes":
            is_gst_on = True
        elif raw_gst_on == "no":
            is_gst_on = False
        company_state = (value(company_node, "STATENAME") or value(company_node, "STATE") or "").strip()[:100] or None
        company_country = (value(company_node, "COUNTRYNAME") or "").strip()[:100] or None
        books_from = _parse_tally_date(value(company_node, "BOOKSFROM") or value(company_node, "STARTINGFROM"))
        co_gst = (value(company_node, "CMPGSTAXNUMBER") or value(company_node, "GSTIN") or value(company_node, "GSTREGNUMBER")).strip()[:32]
        if co_gst:
            direct_co_gstin = co_gst

    gst_registrations: list[dict[str, Any]] = []
    seen_units: set[str] = set()
    for unit in catalog.get("tax_units") or []:
        u_name = (name(unit) or "").strip() or "Registration"
        gstin = (value(unit, "GSTREGNUMBER") or value(unit, "GSTIN") or "").strip()[:32]
        if not gstin:
            continue
        u_state = (value(unit, "STATENAME") or value(unit, "STATE") or "").strip()[:100] or None
        reg_type = (value(unit, "GSTREGISTRATIONTYPE") or "").strip()[:64] or None
        dedup_key = f"{u_name.casefold()}::{gstin.casefold()}"
        if dedup_key in seen_units:
            continue
        seen_units.add(dedup_key)
        gst_registrations.append(
            {
                "name": u_name[:120],
                "gstin": gstin,
                "state": u_state,
                "registration_type": reg_type,
            }
        )

    company_gstin = gst_registrations[0]["gstin"] if gst_registrations else direct_co_gstin
    return {
        "company_node": company_node,
        "is_gst_on": is_gst_on,
        "company_gstin": company_gstin,
        "company_state": company_state,
        "company_country": company_country,
        "books_from": books_from,
        "gst_registrations": gst_registrations or None,
    }


def _parse_due_date(bill_node: Any, vdate: date) -> str | None:
    raw = value(bill_node, "BILLCREDITPERIOD") or value(bill_node, "DUECREDITPERIOD")
    if not raw:
        return None
    parsed_date = _parse_tally_date(raw)
    if parsed_date is not None:
        return parsed_date.isoformat()
    m = _DAYS_RE.match(raw)
    if m:
        return (vdate + timedelta(days=int(m.group(1)))).isoformat()
    return None


def normalize_voucher_xml(
    node: Any,
    *,
    ledger_guid_by_name: dict[str, str] | None = None,
    ledger_group_by_name: dict[str, str | None] | None = None,
    item_guid_by_name: dict[str, str] | None = None,
    item_unit_by_name: dict[str, str | None] | None = None,
) -> dict[str, Any] | None:
    guid = value(node, "GUID")
    vdate = _parse_tally_date(value(node, "DATE"))
    vtype = (value(node, "VOUCHERTYPENAME") or node.get("VCHTYPE") or "").strip()
    if not guid or vdate is None or not vtype:
        return None

    l_guids = ledger_guid_by_name or {}
    l_groups = ledger_group_by_name or {}
    i_guids = item_guid_by_name or {}
    i_units = item_unit_by_name or {}

    party_name = value(node, "PARTYLEDGERNAME").strip() or None
    is_cancelled = value(node, "ISCANCELLED").casefold() == "yes"
    is_optional = value(node, "ISOPTIONAL").casefold() == "yes"

    inventory_rows: list[dict[str, Any]] = []
    inv_nodes = node.findall("ALLINVENTORYENTRIES.LIST") or node.findall("INVENTORYENTRIES.LIST")
    for entry in inv_nodes:
        item_name = value(entry, "STOCKITEMNAME").strip()
        if not item_name:
            continue
        fallback_unit = i_units.get(item_name)
        qty_raw = value(entry, "BILLEDQTY") or value(entry, "ACTUALQTY")
        qty, unit = _parse_qty_unit(qty_raw, fallback_unit)
        qty = abs(qty).quantize(Decimal("0.0001"))

        rate, rate_unit = _parse_rate(value(entry, "RATE"))
        rate = abs(rate).quantize(Decimal("0.0001"))
        unit = (unit or rate_unit or fallback_unit)
        if unit:
            unit = unit[:64]

        amount = abs(_parse_decimal_safe(value(entry, "AMOUNT"), Decimal("0.00"))).quantize(Decimal("0.01"))
        if qty > 0 and rate > 0:
            gross = (qty * rate).quantize(Decimal("0.01"))
            discount_amount = (gross - amount).quantize(Decimal("0.01")) if gross > amount else Decimal("0.00")
        else:
            discount_amount = Decimal("0.00")

        gst_rate = _extract_rate_details_gst(entry)
        inventory_rows.append(
            {
                "voucher_date": vdate.isoformat(),
                "voucher_type": vtype[:100],
                "party_name": party_name[:255] if party_name else None,
                "item_guid": i_guids.get(item_name),
                "item_name": item_name[:255],
                "quantity": str(qty),
                "unit": unit,
                "rate": str(rate),
                "discount_amount": str(discount_amount),
                "amount": str(amount),
                "gst_rate": str(gst_rate) if gst_rate is not None else None,
            }
        )

    ledger_rows: list[dict[str, Any]] = []
    le_nodes = node.findall("ALLLEDGERENTRIES.LIST") or node.findall("LEDGERENTRIES.LIST")
    party_total = Decimal("0.00")
    matched_party_ledger = False
    for le in le_nodes:
        lname = value(le, "LEDGERNAME").strip()
        if not lname:
            continue
        le_amount = _parse_decimal_safe(value(le, "AMOUNT"), Decimal("0.00")).quantize(Decimal("0.01"))
        deemed_pos = value(le, "ISDEEMEDPOSITIVE").casefold() == "yes"
        lguid = l_guids.get(lname)
        lgroup = l_groups.get(lname)
        if party_name and lname == party_name:
            party_total += abs(le_amount)
            matched_party_ledger = True

        bills = [b for b in le.findall("BILLALLOCATIONS.LIST") if value(b, "NAME")]
        if bills:
            for b in bills:
                bill_amt_raw = value(b, "AMOUNT")
                bill_amt = (
                    _parse_decimal_safe(bill_amt_raw, le_amount).quantize(Decimal("0.01"))
                    if bill_amt_raw
                    else le_amount
                )
                ledger_rows.append(
                    {
                        "voucher_date": vdate.isoformat(),
                        "ledger_guid": lguid,
                        "ledger_name": lname[:255],
                        "ledger_group": lgroup[:255] if lgroup else None,
                        "amount": str(bill_amt),
                        "is_deemed_positive": deemed_pos,
                        "bill_ref_name": value(b, "NAME")[:255],
                        "bill_type": (value(b, "BILLTYPE") or None),
                        "due_date": _parse_due_date(b, vdate),
                    }
                )
        else:
            ledger_rows.append(
                {
                    "voucher_date": vdate.isoformat(),
                    "ledger_guid": lguid,
                    "ledger_name": lname[:255],
                    "ledger_group": lgroup[:255] if lgroup else None,
                    "amount": str(le_amount),
                    "is_deemed_positive": deemed_pos,
                    "bill_ref_name": None,
                    "bill_type": None,
                    "due_date": None,
                }
            )

    if matched_party_ledger and party_total > 0:
        total_amount = party_total.quantize(Decimal("0.01"))
    elif inventory_rows:
        total_amount = sum((Decimal(r["amount"]) for r in inventory_rows), Decimal("0.00")).quantize(Decimal("0.01"))
    else:
        total_amount = max((abs(Decimal(r["amount"])) for r in ledger_rows), default=Decimal("0.00")).quantize(
            Decimal("0.01")
        )

    vno = value(node, "VOUCHERNUMBER").strip() or None
    ref_no = value(node, "REFERENCE").strip() or None
    narr = value(node, "NARRATION").strip() or None

    return {
        "guid": guid[:250],
        "master_id": _node_optional_int(node, "PHILIXAMASTERID", "MASTERID"),
        "alter_id": _node_int(node, "PHILIXAALTERID", "ALTERID", default=0),
        "voucher_number": vno[:128] if vno else None,
        "reference_no": ref_no[:128] if ref_no else None,
        "voucher_date": vdate.isoformat(),
        "voucher_type": vtype[:100],
        "party_ledger_guid": l_guids.get(party_name) if party_name else None,
        "party_name": party_name[:255] if party_name else None,
        "total_amount": str(total_amount),
        "is_cancelled": is_cancelled,
        "is_optional": is_optional,
        "narration": narr,
        "inventory_lines": inventory_rows,
        "ledger_lines": ledger_rows,
    }


def validate_alter_sync_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise TallyError("Invalid alter_sync payload.")
    allowed = {"last_master_alter_id", "last_voucher_alter_id", "as_of"}
    if set(payload) - allowed:
        raise TallyError("Unexpected alter_sync payload fields.")
    m_id = payload.get("last_master_alter_id", 0)
    v_id = payload.get("last_voucher_alter_id", 0)
    if (
        isinstance(m_id, bool)
        or isinstance(v_id, bool)
        or not isinstance(m_id, int)
        or not isinstance(v_id, int)
        or m_id < 0
        or v_id < 0
    ):
        raise TallyError("Invalid AlterID watermark values.")
    as_of = payload.get("as_of")
    if as_of is not None:
        if not isinstance(as_of, str):
            raise TallyError("Invalid as_of date.")
        date.fromisoformat(as_of)
    return {"last_master_alter_id": m_id, "last_voucher_alter_id": v_id, "as_of": as_of}


def _paginate_records(records: list[dict[str, Any]]) -> tuple[list[list[dict[str, Any]]], list[str]]:
    pages: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    current_bytes = 2
    for rec in records:
        encoded = json.dumps(rec, sort_keys=True).encode("utf-8")
        if len(encoded) > WAREHOUSE_MAX_PAGE_BYTES:
            raise TallyError("Warehouse record exceeds page limit.")
        if current and (len(current) >= WAREHOUSE_PAGE_SIZE or current_bytes + len(encoded) + 2 > WAREHOUSE_MAX_PAGE_BYTES):
            pages.append(current)
            current = []
            current_bytes = 2
        current.append(rec)
        current_bytes += len(encoded) + 2
    if current:
        pages.append(current)
    hashes = [hashlib.sha256(json.dumps(p, sort_keys=True).encode("utf-8")).hexdigest() for p in pages]
    return pages, hashes


async def execute_alter_sync_delta(
    connector: Any,
    company: str,
    identity: str,
    payload: Any,
    generation: str | None,
    page: int | None,
    journal_path: str,
) -> dict[str, Any]:
    from app.services.tally.tally_sync_protocol import journal

    if generation is not None:
        if not isinstance(generation, str) or not re.fullmatch(r"[a-f0-9]{32}", generation) or type(page) is not int:
            raise TallyError("Invalid alter_sync page request.")
        with journal(journal_path) as db:
            record = db.execute("SELECT payload, created FROM snapshots WHERE key=?", ("alter_sync:" + generation,)).fetchone()
        if not record or record[1] < time.time() - 600:
            raise TallyError("alter_sync generation expired.")
        stored = json.loads(record[0])
        if (stored.get("company"), stored.get("identity")) != (company, identity) or not 0 <= page < len(stored["pages"]):
            raise TallyError("alter_sync page scope mismatch.")
        return {"company": company, "identity": identity, "generation": generation, "page": page, "records": stored["pages"][page]}

    clean_payload = validate_alter_sync_payload(payload or {})
    min_master = clean_payload["last_master_alter_id"]
    min_voucher = clean_payload["last_voucher_alter_id"]
    as_of = clean_payload["as_of"] or _today_ist()

    group_nodes = await connector.collection_after_alter_id("Group", company, 0)
    ancestry = build_group_ancestry(group_nodes)

    all_ledgers_for_lookup = (
        await connector.collection_after_alter_id("Ledger", company, 0)
        if min_master > 0 and min_voucher >= 0
        else None
    )
    ledger_delta_nodes = (
        all_ledgers_for_lookup
        if all_ledgers_for_lookup is not None and min_master == 0
        else await connector.collection_after_alter_id("Ledger", company, min_master)
    )
    item_delta_nodes = await connector.collection_after_alter_id("StockItem", company, min_master, as_of=as_of)

    # Always resolve item/ledger identity lookups even on incremental deltas.
    if all_ledgers_for_lookup is None:
        all_ledgers_for_lookup = ledger_delta_nodes
    all_items_for_lookup = (
        item_delta_nodes
        if min_master == 0
        else await connector.collection_after_alter_id("StockItem", company, 0, as_of=as_of)
    )

    ledger_guid_by_name: dict[str, str] = {}
    ledger_group_by_name: dict[str, str | None] = {}
    for ln in all_ledgers_for_lookup:
        lname = name(ln).strip()
        lguid = value(ln, "GUID")
        if lname and lguid:
            ledger_guid_by_name[lname] = lguid
            ledger_group_by_name[lname] = value(ln, "PARENT").strip() or None

    item_guid_by_name: dict[str, str] = {}
    item_unit_by_name: dict[str, str | None] = {}
    for sn in all_items_for_lookup:
        sname = name(sn).strip()
        sguid = value(sn, "GUID")
        if sname and sguid:
            item_guid_by_name[sname] = sguid
            item_unit_by_name[sname] = value(sn, "BASEUNITS").strip() or None

    voucher_nodes = await connector.collection_after_alter_id("Voucher", company, min_voucher)

    records: list[dict[str, Any]] = []
    max_master_alter_id = min_master
    max_voucher_alter_id = min_voucher
    counts = {"ledgers": 0, "stock_items": 0, "vouchers": 0}

    for ln in ledger_delta_nodes:
        row = normalize_ledger_xml(ln, ancestry)
        if row:
            max_master_alter_id = max(max_master_alter_id, row["alter_id"])
            records.append({"kind": "ledger", "row": row})
            counts["ledgers"] += 1

    for sn in item_delta_nodes:
        row = normalize_stock_item_xml(sn)
        if row:
            max_master_alter_id = max(max_master_alter_id, row["alter_id"])
            records.append({"kind": "stock_item", "row": row})
            counts["stock_items"] += 1

    for vn in voucher_nodes:
        row = normalize_voucher_xml(
            vn,
            ledger_guid_by_name=ledger_guid_by_name,
            ledger_group_by_name=ledger_group_by_name,
            item_guid_by_name=item_guid_by_name,
            item_unit_by_name=item_unit_by_name,
        )
        if row:
            max_voucher_alter_id = max(max_voucher_alter_id, row["alter_id"])
            records.append({"kind": "voucher", "row": row})
            counts["vouchers"] += 1

    pages, hashes = _paginate_records(records)
    if len(hashes) > WAREHOUSE_MAX_PAGES:
        raise TallyError("alter_sync exceeds maximum page limit.")

    gen = uuid.uuid4().hex
    collected_at = _utcnow().isoformat()
    with journal(journal_path) as db:
        db.execute("DELETE FROM snapshots WHERE created < ?", (time.time() - 600,))
        db.execute(
            "INSERT INTO snapshots VALUES (?,?,?)",
            ("alter_sync:" + gen, json.dumps({"company": company, "identity": identity, "pages": pages}), time.time()),
        )

    return {
        "company": company,
        "identity": identity,
        "generation": gen,
        "collected_at": collected_at,
        "max_master_alter_id": max_master_alter_id,
        "max_voucher_alter_id": max_voucher_alter_id,
        "counts": counts,
        "hashes": hashes,
    }


async def execute_alter_guid_reconcile(
    connector: Any,
    company: str,
    identity: str,
    payload: Any,
    generation: str | None,
    page: int | None,
    journal_path: str,
) -> dict[str, Any]:
    from app.services.tally.tally_sync_protocol import journal

    if generation is not None:
        if not isinstance(generation, str) or not re.fullmatch(r"[a-f0-9]{32}", generation) or type(page) is not int:
            raise TallyError("Invalid alter_guid_reconcile page request.")
        with journal(journal_path) as db:
            record = db.execute("SELECT payload, created FROM snapshots WHERE key=?", ("alter_guid:" + generation,)).fetchone()
        if not record or record[1] < time.time() - 600:
            raise TallyError("alter_guid_reconcile generation expired.")
        stored = json.loads(record[0])
        if (stored.get("company"), stored.get("identity")) != (company, identity) or not 0 <= page < len(stored["pages"]):
            raise TallyError("alter_guid_reconcile page scope mismatch.")
        return {"company": company, "identity": identity, "generation": generation, "page": page, "records": stored["pages"][page]}

    records: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for kind, label in (("Ledger", "ledgers"), ("StockItem", "stock_items"), ("Voucher", "vouchers")):
        nodes = await connector.collection_after_alter_id(kind, company, 0, guid_only=True)
        guids = sorted({value(n, "GUID")[:250] for n in nodes if value(n, "GUID")})
        counts[label] = len(guids)
        for guid in guids:
            records.append({"kind": label, "guid": guid})

    pages, hashes = _paginate_records(records)
    gen = uuid.uuid4().hex
    with journal(journal_path) as db:
        db.execute("DELETE FROM snapshots WHERE created < ?", (time.time() - 600,))
        db.execute(
            "INSERT INTO snapshots VALUES (?,?,?)",
            ("alter_guid:" + gen, json.dumps({"company": company, "identity": identity, "pages": pages}), time.time()),
        )

    return {
        "company": company,
        "identity": identity,
        "generation": gen,
        "collected_at": _utcnow().isoformat(),
        "counts": counts,
        "hashes": hashes,
    }


async def _ensure_watermark(db: AsyncSession, organization_id: str, company_id: str) -> TallySyncWatermark:
    stmt = (
        pg_insert(TallySyncWatermark)
        .values(
            company_id=company_id,
            organization_id=organization_id,
            last_master_alter_id=0,
            last_voucher_alter_id=0,
            status="idle",
        )
        .on_conflict_do_nothing(index_elements=["company_id"])
    )
    await db.execute(stmt)
    watermark = await db.get(TallySyncWatermark, company_id, populate_existing=True)
    assert watermark is not None
    return watermark


async def upsert_warehouse_delta(
    db: AsyncSession,
    organization_id: str,
    company_id: str,
    records: list[dict[str, Any]],
    *,
    max_master_alter_id: int | None = None,
    max_voucher_alter_id: int | None = None,
    commit: bool = True,
) -> dict[str, int]:
    """Idempotently upsert normalized ledgers, stock items, vouchers, and child lines inside one transaction."""
    watermark = await _ensure_watermark(db, organization_id, company_id)
    now_ts = _utcnow()
    counts = {"ledgers": 0, "stock_items": 0, "vouchers": 0, "inventory_lines": 0, "ledger_lines": 0}

    ledgers = [r["row"] for r in records if r.get("kind") == "ledger"]
    stock_items = [r["row"] for r in records if r.get("kind") == "stock_item"]
    vouchers = [r["row"] for r in records if r.get("kind") == "voucher"]

    observed_master_alter = watermark.last_master_alter_id
    observed_voucher_alter = watermark.last_voucher_alter_id

    if ledgers:
        dedup_ledgers = {row["guid"]: row for row in ledgers}
        ledger_values = []
        for row in dedup_ledgers.values():
            alter_val = int(row.get("alter_id") or 0)
            observed_master_alter = max(observed_master_alter, alter_val)
            ledger_values.append(
                {
                    "id": uuid.uuid4().hex,
                    "organization_id": organization_id,
                    "company_id": company_id,
                    "guid": row["guid"],
                    "master_id": row.get("master_id"),
                    "alter_id": alter_val,
                    "name": row["name"],
                    "parent_group": row.get("parent_group"),
                    "group_lineage": row.get("group_lineage"),
                    "gstin": row.get("gstin"),
                    "gst_registration_type": row.get("gst_registration_type"),
                    "state": row.get("state"),
                    "closing_balance": Decimal(str(row.get("closing_balance") or "0.00")),
                    "is_supplier": bool(row.get("is_supplier")),
                    "is_customer": bool(row.get("is_customer")),
                    "is_deleted": False,
                    "updated_at": now_ts,
                }
            )
        stmt = pg_insert(DimTallyLedger).values(ledger_values)
        stmt = stmt.on_conflict_do_update(
            index_elements=["company_id", "guid"],
            set_={
                "master_id": stmt.excluded.master_id,
                "alter_id": stmt.excluded.alter_id,
                "name": stmt.excluded.name,
                "parent_group": stmt.excluded.parent_group,
                "group_lineage": func.coalesce(stmt.excluded.group_lineage, DimTallyLedger.group_lineage),
                "gstin": func.coalesce(stmt.excluded.gstin, DimTallyLedger.gstin),
                "gst_registration_type": func.coalesce(stmt.excluded.gst_registration_type, DimTallyLedger.gst_registration_type),
                "state": func.coalesce(stmt.excluded.state, DimTallyLedger.state),
                "closing_balance": stmt.excluded.closing_balance,
                "is_supplier": stmt.excluded.is_supplier,
                "is_customer": stmt.excluded.is_customer,
                "is_deleted": False,
                "updated_at": stmt.excluded.updated_at,
            },
        )
        await db.execute(stmt)
        counts["ledgers"] = len(ledger_values)

    if stock_items:
        dedup_items = {row["guid"]: row for row in stock_items}
        item_values = []
        for row in dedup_items.values():
            alter_val = int(row.get("alter_id") or 0)
            observed_master_alter = max(observed_master_alter, alter_val)
            gst_raw = row.get("gst_rate")
            item_values.append(
                {
                    "id": uuid.uuid4().hex,
                    "organization_id": organization_id,
                    "company_id": company_id,
                    "guid": row["guid"],
                    "master_id": row.get("master_id"),
                    "alter_id": alter_val,
                    "name": row["name"],
                    "parent_group": row.get("parent_group"),
                    "base_unit": row.get("base_unit"),
                    "hsn_code": row.get("hsn_code"),
                    "gst_rate": Decimal(str(gst_raw)) if gst_raw is not None else None,
                    "hsn_source": row.get("hsn_source"),
                    "closing_qty": Decimal(str(row.get("closing_qty") or "0")),
                    "closing_value": Decimal(str(row.get("closing_value") or "0.00")),
                    "is_deleted": False,
                    "updated_at": now_ts,
                }
            )
        stmt = pg_insert(DimTallyStockItem).values(item_values)
        stmt = stmt.on_conflict_do_update(
            index_elements=["company_id", "guid"],
            set_={
                "master_id": stmt.excluded.master_id,
                "alter_id": stmt.excluded.alter_id,
                "name": stmt.excluded.name,
                "parent_group": stmt.excluded.parent_group,
                "base_unit": stmt.excluded.base_unit,
                "hsn_code": func.coalesce(stmt.excluded.hsn_code, DimTallyStockItem.hsn_code),
                "gst_rate": func.coalesce(stmt.excluded.gst_rate, DimTallyStockItem.gst_rate),
                "hsn_source": func.coalesce(stmt.excluded.hsn_source, DimTallyStockItem.hsn_source),
                "closing_qty": stmt.excluded.closing_qty,
                "closing_value": stmt.excluded.closing_value,
                "is_deleted": False,
                "updated_at": stmt.excluded.updated_at,
            },
        )
        await db.execute(stmt)
        counts["stock_items"] = len(item_values)

    if vouchers:
        dedup_vouchers = {row["guid"]: row for row in vouchers}
        voucher_values = []
        for row in dedup_vouchers.values():
            alter_val = int(row.get("alter_id") or 0)
            observed_voucher_alter = max(observed_voucher_alter, alter_val)
            vdate = (
                row["voucher_date"]
                if isinstance(row["voucher_date"], date)
                else date.fromisoformat(str(row["voucher_date"]))
            )
            voucher_values.append(
                {
                    "id": uuid.uuid4().hex,
                    "organization_id": organization_id,
                    "company_id": company_id,
                    "guid": row["guid"],
                    "master_id": row.get("master_id"),
                    "alter_id": alter_val,
                    "voucher_number": row.get("voucher_number"),
                    "reference_no": row.get("reference_no"),
                    "voucher_date": vdate,
                    "voucher_type": row["voucher_type"],
                    "party_ledger_guid": row.get("party_ledger_guid"),
                    "party_name": row.get("party_name"),
                    "total_amount": Decimal(str(row.get("total_amount") or "0.00")),
                    "is_cancelled": bool(row.get("is_cancelled")),
                    "is_optional": bool(row.get("is_optional")),
                    "is_deleted": False,
                    "narration": row.get("narration"),
                    "updated_at": now_ts,
                }
            )
        stmt = pg_insert(FactTallyVoucher).values(voucher_values)
        stmt = stmt.on_conflict_do_update(
            index_elements=["company_id", "guid"],
            set_={
                "master_id": stmt.excluded.master_id,
                "alter_id": stmt.excluded.alter_id,
                "voucher_number": stmt.excluded.voucher_number,
                "reference_no": stmt.excluded.reference_no,
                "voucher_date": stmt.excluded.voucher_date,
                "voucher_type": stmt.excluded.voucher_type,
                "party_ledger_guid": stmt.excluded.party_ledger_guid,
                "party_name": stmt.excluded.party_name,
                "total_amount": stmt.excluded.total_amount,
                "is_cancelled": stmt.excluded.is_cancelled,
                "is_optional": stmt.excluded.is_optional,
                "is_deleted": False,
                "narration": stmt.excluded.narration,
                "updated_at": stmt.excluded.updated_at,
            },
        ).returning(FactTallyVoucher.id, FactTallyVoucher.guid)

        res = await db.execute(stmt)
        voucher_id_by_guid = {guid_val: vid for vid, guid_val in res.all()}
        voucher_ids = list(voucher_id_by_guid.values())

        if voucher_ids:
            await db.execute(delete(FactTallyVoucherInventory).where(FactTallyVoucherInventory.voucher_id.in_(voucher_ids)))
            await db.execute(delete(FactTallyVoucherLedger).where(FactTallyVoucherLedger.voucher_id.in_(voucher_ids)))

        inv_insert_rows: list[dict[str, Any]] = []
        led_insert_rows: list[dict[str, Any]] = []
        for guid_val, row in dedup_vouchers.items():
            vid = voucher_id_by_guid[guid_val]
            for inv in row.get("inventory_lines") or []:
                iv_date = (
                    inv["voucher_date"]
                    if isinstance(inv["voucher_date"], date)
                    else date.fromisoformat(str(inv["voucher_date"]))
                )
                gst_raw = inv.get("gst_rate")
                inv_insert_rows.append(
                    {
                        "id": uuid.uuid4().hex,
                        "organization_id": organization_id,
                        "company_id": company_id,
                        "voucher_id": vid,
                        "voucher_date": iv_date,
                        "voucher_type": inv["voucher_type"],
                        "party_name": inv.get("party_name"),
                        "item_guid": inv.get("item_guid"),
                        "item_name": inv["item_name"],
                        "quantity": Decimal(str(inv["quantity"])),
                        "unit": inv.get("unit"),
                        "rate": Decimal(str(inv.get("rate") or "0")),
                        "discount_amount": Decimal(str(inv.get("discount_amount") or "0.00")),
                        "amount": Decimal(str(inv["amount"])),
                        "gst_rate": Decimal(str(gst_raw)) if gst_raw is not None else None,
                    }
                )
            for le in row.get("ledger_lines") or []:
                le_date = (
                    le["voucher_date"]
                    if isinstance(le["voucher_date"], date)
                    else date.fromisoformat(str(le["voucher_date"]))
                )
                due_raw = le.get("due_date")
                due_val = (
                    due_raw
                    if isinstance(due_raw, date)
                    else (date.fromisoformat(str(due_raw)) if due_raw else None)
                )
                led_insert_rows.append(
                    {
                        "id": uuid.uuid4().hex,
                        "organization_id": organization_id,
                        "company_id": company_id,
                        "voucher_id": vid,
                        "voucher_date": le_date,
                        "ledger_guid": le.get("ledger_guid"),
                        "ledger_name": le["ledger_name"],
                        "ledger_group": le.get("ledger_group"),
                        "amount": Decimal(str(le["amount"])),
                        "is_deemed_positive": bool(le.get("is_deemed_positive")),
                        "bill_ref_name": le.get("bill_ref_name"),
                        "bill_type": le.get("bill_type"),
                        "due_date": due_val,
                    }
                )

        if inv_insert_rows:
            await db.execute(pg_insert(FactTallyVoucherInventory).values(inv_insert_rows))
        if led_insert_rows:
            await db.execute(pg_insert(FactTallyVoucherLedger).values(led_insert_rows))

        counts["vouchers"] = len(voucher_values)
        counts["inventory_lines"] = len(inv_insert_rows)
        counts["ledger_lines"] = len(led_insert_rows)

    if max_master_alter_id is not None:
        observed_master_alter = max(observed_master_alter, max_master_alter_id)
    if max_voucher_alter_id is not None:
        observed_voucher_alter = max(observed_voucher_alter, max_voucher_alter_id)

    watermark.last_master_alter_id = observed_master_alter
    watermark.last_voucher_alter_id = observed_voucher_alter
    watermark.last_synced_at = now_ts
    watermark.masters_synced_at = now_ts
    watermark.status = "synced"
    watermark.error = None

    if commit:
        await db.commit()
    else:
        await db.flush()
    return counts


async def sync_warehouse_from_snapshot(
    db: AsyncSession,
    organization_id: str,
    company_id: str,
    company_name: str,
    raw_catalog: dict[str, Any],
    *,
    snapshot_items: list[dict[str, Any]] | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Enrich warehouse masters + company GST profile directly from tally_snapshots.catalog (zero .exe reinstall)."""
    from app.services.tally.tally_sync_protocol import deserialize_catalog

    led_sample = raw_catalog.get("ledgers") or []
    if led_sample and not isinstance(led_sample[0], str):
        catalog = raw_catalog
    else:
        catalog = deserialize_catalog(raw_catalog)

    watermark = await _ensure_watermark(db, organization_id, company_id)
    now_ts = _utcnow()

    profile = extract_company_gst_profile(catalog, company_name)
    watermark.is_gst_on = profile["is_gst_on"]
    if profile["company_gstin"] is not None:
        watermark.company_gstin = profile["company_gstin"]
    if profile["company_state"] is not None:
        watermark.company_state = profile["company_state"]
    if profile["company_country"] is not None:
        watermark.company_country = profile["company_country"]
    if profile["books_from"] is not None:
        watermark.books_from = profile["books_from"]
    if profile["gst_registrations"] is not None:
        watermark.gst_registrations = profile["gst_registrations"]
    watermark.masters_synced_at = now_ts
    # NEVER set watermark.last_synced_at here; only full AlterID voucher sync marks transactions synced.

    group_ancestry = build_group_ancestry(catalog.get("groups") or [])
    stock_group_map = {
        name(sg).strip().casefold(): sg
        for sg in (catalog.get("stock_groups") or [])
        if name(sg).strip()
    }
    qty_overlay: dict[str, str] = {}
    for row in snapshot_items or []:
        if isinstance(row, dict) and row.get("item") and row.get("quantity") not in (None, ""):
            qty_overlay[str(row["item"]).strip().casefold()] = str(row["quantity"])

    counts = {"ledgers": 0, "stock_items": 0, "company_gst_updated": True}

    ledger_rows: list[dict[str, Any]] = []
    for node in catalog.get("ledgers") or []:
        norm = normalize_ledger_xml(node, group_ancestry)
        if not norm:
            continue
        ledger_rows.append(
            {
                "id": uuid.uuid4().hex,
                "organization_id": organization_id,
                "company_id": company_id,
                "guid": norm["guid"],
                "master_id": norm["master_id"],
                "alter_id": norm["alter_id"],
                "name": norm["name"],
                "parent_group": norm["parent_group"],
                "group_lineage": norm["group_lineage"],
                "gstin": norm["gstin"],
                "gst_registration_type": norm["gst_registration_type"],
                "state": norm["state"],
                "closing_balance": Decimal(str(norm["closing_balance"])),
                "is_supplier": bool(norm["is_supplier"]),
                "is_customer": bool(norm["is_customer"]),
                "is_deleted": False,
                "updated_at": now_ts,
            }
        )
    if ledger_rows:
        dedup_ledgers = {r["guid"]: r for r in ledger_rows}
        stmt = pg_insert(DimTallyLedger).values(list(dedup_ledgers.values()))
        stmt = stmt.on_conflict_do_update(
            index_elements=["company_id", "guid"],
            set_={
                "master_id": func.coalesce(stmt.excluded.master_id, DimTallyLedger.master_id),
                "alter_id": case(
                    (DimTallyLedger.alter_id > stmt.excluded.alter_id, DimTallyLedger.alter_id),
                    else_=stmt.excluded.alter_id,
                ),
                "name": stmt.excluded.name,
                "parent_group": stmt.excluded.parent_group,
                "group_lineage": func.coalesce(stmt.excluded.group_lineage, DimTallyLedger.group_lineage),
                "gstin": func.coalesce(stmt.excluded.gstin, DimTallyLedger.gstin),
                "gst_registration_type": func.coalesce(stmt.excluded.gst_registration_type, DimTallyLedger.gst_registration_type),
                "state": func.coalesce(stmt.excluded.state, DimTallyLedger.state),
                "closing_balance": case(
                    (
                        ((DimTallyLedger.alter_id > 0) & (DimTallyLedger.alter_id >= stmt.excluded.alter_id))
                        | ((stmt.excluded.closing_balance == Decimal("0.00")) & (DimTallyLedger.closing_balance != Decimal("0.00"))),
                        DimTallyLedger.closing_balance,
                    ),
                    else_=stmt.excluded.closing_balance,
                ),
                "is_supplier": stmt.excluded.is_supplier,
                "is_customer": stmt.excluded.is_customer,
                "is_deleted": False,
                "updated_at": now_ts,
            },
        )
        await db.execute(stmt)
        counts["ledgers"] = len(dedup_ledgers)

    item_rows: list[dict[str, Any]] = []
    for node in catalog.get("items") or []:
        norm = normalize_stock_item_xml(
            node, stock_group_map=stock_group_map, company_node=profile["company_node"]
        )
        if not norm:
            continue
        closing_qty_dec = Decimal(str(norm["closing_qty"]))
        if closing_qty_dec == Decimal("0") and norm["name"].casefold() in qty_overlay:
            closing_qty_dec = _parse_decimal_safe(qty_overlay[norm["name"].casefold()], Decimal("0")).quantize(Decimal("0.0001"))
        gst_raw = norm["gst_rate"]
        item_rows.append(
            {
                "id": uuid.uuid4().hex,
                "organization_id": organization_id,
                "company_id": company_id,
                "guid": norm["guid"],
                "master_id": norm["master_id"],
                "alter_id": norm["alter_id"],
                "name": norm["name"],
                "parent_group": norm["parent_group"],
                "base_unit": norm["base_unit"],
                "hsn_code": norm["hsn_code"],
                "gst_rate": Decimal(str(gst_raw)) if gst_raw is not None else None,
                "hsn_source": norm["hsn_source"],
                "closing_qty": closing_qty_dec,
                "closing_value": Decimal(str(norm["closing_value"])),
                "is_deleted": False,
                "updated_at": now_ts,
            }
        )
    if item_rows:
        dedup_items = {r["guid"]: r for r in item_rows}
        stmt = pg_insert(DimTallyStockItem).values(list(dedup_items.values()))
        stmt = stmt.on_conflict_do_update(
            index_elements=["company_id", "guid"],
            set_={
                "master_id": func.coalesce(stmt.excluded.master_id, DimTallyStockItem.master_id),
                "alter_id": case(
                    (DimTallyStockItem.alter_id > stmt.excluded.alter_id, DimTallyStockItem.alter_id),
                    else_=stmt.excluded.alter_id,
                ),
                "name": stmt.excluded.name,
                "parent_group": stmt.excluded.parent_group,
                "base_unit": func.coalesce(stmt.excluded.base_unit, DimTallyStockItem.base_unit),
                "hsn_code": func.coalesce(stmt.excluded.hsn_code, DimTallyStockItem.hsn_code),
                "gst_rate": func.coalesce(stmt.excluded.gst_rate, DimTallyStockItem.gst_rate),
                "hsn_source": func.coalesce(stmt.excluded.hsn_source, DimTallyStockItem.hsn_source),
                "closing_qty": case(
                    ((DimTallyStockItem.alter_id > 0) & (DimTallyStockItem.alter_id >= stmt.excluded.alter_id), DimTallyStockItem.closing_qty),
                    else_=stmt.excluded.closing_qty,
                ),
                "closing_value": case(
                    (
                        ((DimTallyStockItem.alter_id > 0) & (DimTallyStockItem.alter_id >= stmt.excluded.alter_id))
                        | ((stmt.excluded.closing_value == Decimal("0.00")) & (DimTallyStockItem.closing_value != Decimal("0.00"))),
                        DimTallyStockItem.closing_value,
                    ),
                    else_=stmt.excluded.closing_value,
                ),
                "is_deleted": False,
                "updated_at": now_ts,
            },
        )
        await db.execute(stmt)
        counts["stock_items"] = len(dedup_items)

    if commit:
        await db.commit()
    else:
        await db.flush()
    return counts


async def reconcile_deleted_guids(
    db: AsyncSession,
    organization_id: str,
    company_id: str,
    active_guids: dict[str, list[str] | set[str]],
    *,
    commit: bool = True,
) -> dict[str, int]:
    """Soft-mark warehouse rows deleted when their GUID is absent from Tally's active GUID set."""
    watermark = await _ensure_watermark(db, organization_id, company_id)
    deleted_counts: dict[str, int] = {}
    targets = (
        ("ledgers", DimTallyLedger),
        ("stock_items", DimTallyStockItem),
        ("vouchers", FactTallyVoucher),
    )
    for key, model in targets:
        if key not in active_guids:
            continue
        active_set = sorted({str(g) for g in active_guids[key] if g})
        conds = [
            model.organization_id == organization_id,
            model.company_id == company_id,
            model.is_deleted.is_(False),
        ]
        if active_set:
            conds.append(model.guid.notin_(active_set))
        res = await db.execute(update(model).where(*conds).values(is_deleted=True, updated_at=_utcnow()))
        deleted_counts[key] = int(res.rowcount or 0)

    watermark.last_reconciled_at = _utcnow()
    if commit:
        await db.commit()
    else:
        await db.flush()
    return deleted_counts


async def _run_sync_op(
    db: AsyncSession,
    company: TallyReadCompany,
    op_name: str,
    *,
    use_bridge: bool,
    payload: dict[str, Any] | None = None,
    generation: str | None = None,
    page: int | None = None,
) -> dict[str, Any]:
    from app.services.tally.tally_sync import operation
    from app.services.tally.tally_sync_protocol import execute_sync

    kwargs: dict[str, Any] = {}
    if payload is not None:
        kwargs["payload"] = payload
    if generation is not None:
        kwargs["generation"] = generation
    if page is not None:
        kwargs["page"] = page

    if use_bridge:
        return await operation(db, company, op_name, **kwargs)
    return await execute_sync(op_name, company=company.name, identity=company.identity, **kwargs)


async def _fetch_verified_warehouse_pages(
    db: AsyncSession,
    company: TallyReadCompany,
    op_name: str,
    *,
    use_bridge: bool,
    payload: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    manifest = await _run_sync_op(db, company, op_name, use_bridge=use_bridge, payload=payload)
    if (manifest.get("company"), manifest.get("identity")) != (company.name, company.identity):
        raise TallyError("Warehouse sync company/identity mismatch.")
    hashes = manifest.get("hashes")
    if not isinstance(hashes, list) or len(hashes) > WAREHOUSE_MAX_PAGES:
        raise TallyError("Warehouse sync manifest invalid.")
    gen = manifest.get("generation")
    all_records: list[dict[str, Any]] = []
    for idx, expected_hash in enumerate(hashes):
        reply = await _run_sync_op(
            db,
            company,
            op_name,
            use_bridge=use_bridge,
            payload=payload,
            generation=gen,
            page=idx,
        )
        entries = reply.get("records")
        if reply.get("generation") != gen or reply.get("page") != idx or not isinstance(entries, list):
            raise TallyError("Warehouse sync page mismatch.")
        encoded = json.dumps(entries, sort_keys=True).encode("utf-8")
        if hashlib.sha256(encoded).hexdigest() != expected_hash:
            raise TallyError("Warehouse sync page checksum mismatch.")
        all_records.extend(entries)
    return manifest, all_records


async def sync_company_warehouse(
    db: AsyncSession,
    company: TallyReadCompany,
    *,
    allow_direct_fallback: bool = False,
    force_reconcile: bool = False,
) -> dict[str, Any]:
    """Synchronize one TallyReadCompany incrementally via AlterID into PostgreSQL warehouse."""
    from app.services.tally.tally_sync import bound_device, company_lock

    async with company_lock(company.id) as locked:
        if not locked:
            return {"status": "skipped", "reason": "lock_busy"}

        async def _try_snapshot_masters_fallback() -> dict[str, Any] | None:
            if not hasattr(db, "get"):
                return None
            snapshot = await db.get(TallySnapshot, company.id)
            if snapshot is None or not isinstance(getattr(snapshot, "catalog", None), dict):
                return None
            wm = await _ensure_watermark(db, company.organization_id, company.id)
            snap_ts = getattr(snapshot, "collected_at", None)
            if wm.masters_synced_at is None or (snap_ts is not None and snap_ts > wm.masters_synced_at) or wm.is_gst_on is None:
                counts = await sync_warehouse_from_snapshot(
                    db,
                    company.organization_id,
                    company.id,
                    company.name,
                    snapshot.catalog,
                    snapshot_items=getattr(snapshot, "items", None),
                    commit=True,
                )
                return {"status": "masters_synced", "reason": "snapshot_fallback_v11", "counts": counts}
            return None

        device = await bound_device(db, company)
        use_bridge = False
        if device is None:
            if not (allow_direct_fallback or os.getenv("PHILIXA_TALLY_ALLOW_LOCAL_READS", "0") == "1"):
                fb = await _try_snapshot_masters_fallback()
                if fb is not None:
                    return fb
                return {"status": "skipped", "reason": "device_required"}
        else:
            v13_ready = False
            redis = None
            try:
                from app.core.redis import get_redis_client

                redis = await get_redis_client()
                v13_ready = bool(
                    await redis.exists("tally:online:" + device.id)
                    and await redis.exists("tally:v13online:" + device.id)
                )
            except Exception:
                v13_ready = False
            finally:
                if redis is not None:
                    try:
                        await redis.aclose()
                    except Exception:
                        pass

            if v13_ready:
                use_bridge = True
            elif not (allow_direct_fallback or os.getenv("PHILIXA_TALLY_ALLOW_LOCAL_READS", "0") == "1"):
                fb = await _try_snapshot_masters_fallback()
                if fb is not None:
                    return fb
                return {"status": "skipped", "reason": "connector_v13_required"}

        watermark = await _ensure_watermark(db, company.organization_id, company.id)
        await db.commit()

        payload = {
            "last_master_alter_id": watermark.last_master_alter_id,
            "last_voucher_alter_id": watermark.last_voucher_alter_id,
            "as_of": _today_ist(),
        }
        try:
            manifest, delta_records = await _fetch_verified_warehouse_pages(
                db, company, "alter_sync_delta", use_bridge=use_bridge, payload=payload
            )
            counts = await upsert_warehouse_delta(
                db,
                company.organization_id,
                company.id,
                delta_records,
                max_master_alter_id=manifest.get("max_master_alter_id"),
                max_voucher_alter_id=manifest.get("max_voucher_alter_id"),
                commit=True,
            )

            deleted_counts: dict[str, int] = {}
            watermark = await db.get(TallySyncWatermark, company.id, populate_existing=True)
            if watermark is not None and getattr(watermark, "is_gst_on", "unset") is None and hasattr(db, "get"):
                snap = await db.get(TallySnapshot, company.id)
                if snap is not None and isinstance(getattr(snap, "catalog", None), dict):
                    await sync_warehouse_from_snapshot(
                        db,
                        company.organization_id,
                        company.id,
                        company.name,
                        snap.catalog,
                        snapshot_items=getattr(snap, "items", None),
                        commit=True,
                    )
                    watermark = await db.get(TallySyncWatermark, company.id, populate_existing=True)
            due_reconcile = force_reconcile or (
                watermark is not None
                and (watermark.last_reconciled_at is None or (_utcnow() - watermark.last_reconciled_at) >= RECONCILE_INTERVAL)
            )
            if due_reconcile:
                _, guid_records = await _fetch_verified_warehouse_pages(
                    db, company, "alter_guid_reconcile", use_bridge=use_bridge, payload={}
                )
                active: dict[str, list[str]] = {"ledgers": [], "stock_items": [], "vouchers": []}
                for rec in guid_records:
                    kind = rec.get("kind")
                    guid_val = rec.get("guid")
                    if kind in active and guid_val:
                        active[kind].append(guid_val)
                deleted_counts = await reconcile_deleted_guids(
                    db, company.organization_id, company.id, active, commit=True
                )

            return {
                "status": "synced",
                "counts": counts,
                "deleted_counts": deleted_counts,
                "max_master_alter_id": manifest.get("max_master_alter_id"),
                "max_voucher_alter_id": manifest.get("max_voucher_alter_id"),
            }
        except Exception as exc:
            await db.rollback()
            try:
                wm = await _ensure_watermark(db, company.organization_id, company.id)
                wm.status = "error"
                wm.error = str(exc)[:500]
                await db.commit()
            except Exception:
                await db.rollback()
            raise


async def alter_sync_tick(ctx: Any) -> None:
    """Periodic ARQ worker job syncing all enabled Tally companies via AlterID."""
    from app.database.session import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        company_ids = list((await db.scalars(select(TallyReadCompany.id).where(TallyReadCompany.enabled.is_(True)))).all())
        for company_id in company_ids:
            company = await db.get(TallyReadCompany, company_id, populate_existing=True)
            if not company or not company.enabled:
                continue
            try:
                await sync_company_warehouse(db, company)
            except TallyError as exc:
                await db.rollback()
                logger.info("alter_sync_tick company=%s skipped=%s", company_id, str(exc)[:150])
            except Exception as exc:
                await db.rollback()
                logger.error("alter_sync_tick company=%s error=%s", company_id, type(exc).__name__)
