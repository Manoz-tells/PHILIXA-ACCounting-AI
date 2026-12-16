"""Unit tests for Tally incremental AlterID collection XML and pure warehouse normalizers."""
from __future__ import annotations

from xml.etree import ElementTree as ET

import pytest

from app.services.tally.tally_connector import TallyError, build_alter_collection_xml
from app.services.tally.tally_warehouse_sync import (
    build_group_ancestry,
    normalize_ledger_xml,
    normalize_stock_item_xml,
    normalize_voucher_xml,
    sync_company_warehouse,
    validate_alter_sync_payload,
)


def test_build_alter_collection_xml_emits_alter_filter_and_date_bounds():
    voucher_xml = build_alter_collection_xml("Voucher", "Philixa Test", min_alter_id=42)
    root = ET.fromstring(voucher_xml)
    assert root.findtext(".//SVCURRENTCOMPANY") == "Philixa Test"
    assert root.findtext(".//SVFROMDATE") == "19000101"
    assert root.findtext(".//SVTODATE") == "20991231"
    formula = root.find('.//SYSTEM[@NAME="PhilixaAlterFilter"]')
    assert formula is not None
    assert formula.text == "$AlterID > 42"

    stock_xml = build_alter_collection_xml("StockItem", "Philixa Test", min_alter_id=0, as_of="2026-12-02")
    stock_root = ET.fromstring(stock_xml)
    assert stock_root.findtext(".//SVFROMDATE") == "19000101"
    assert stock_root.findtext(".//SVCURRENTDATE") == "20261202"
    assert stock_root.find('.//SYSTEM[@NAME="PhilixaAlterFilter"]') is None

    guid_xml = build_alter_collection_xml("Voucher", "Philixa Test", guid_only=True)
    guid_root = ET.fromstring(guid_xml)
    methods = [el.text for el in guid_root.findall(".//NATIVEMETHOD")]
    assert methods == ["GUID"]


@pytest.mark.parametrize("bad_kind", ["Company", "CostCentre", "", "Ledger;DROP"])
def test_build_alter_collection_xml_rejects_bad_kind(bad_kind):
    with pytest.raises(TallyError):
        build_alter_collection_xml(bad_kind, "Philixa Test", min_alter_id=0)


@pytest.mark.parametrize("bad_alter", [-1, True, "10", 1.5])
def test_build_alter_collection_xml_rejects_invalid_alter_id(bad_alter):
    with pytest.raises(TallyError):
        build_alter_collection_xml("Voucher", "Philixa Test", min_alter_id=bad_alter)


def test_normalize_ledger_with_nested_sundry_ancestry():
    groups = [
        ET.fromstring('<GROUP NAME="Trade Vendors"><PARENT>Sundry Creditors</PARENT></GROUP>'),
        ET.fromstring('<GROUP NAME="Local Trade Vendors"><PARENT>Trade Vendors</PARENT></GROUP>'),
        ET.fromstring('<GROUP NAME="Retail Debtors"><PARENT>Sundry Debtors</PARENT></GROUP>'),
    ]
    ancestry = build_group_ancestry(groups)

    supplier_node = ET.fromstring(
        """
        <LEDGER NAME="Sharma Traders">
            <GUID>led-guid-1</GUID>
            <PARENT>Local Trade Vendors</PARENT>
            <PHILIXAMASTERID>101</PHILIXAMASTERID>
            <PHILIXAALTERID>205</PHILIXAALTERID>
            <PHILIXACLOSINGBAL>-8750.00</PHILIXACLOSINGBAL>
            <LEDSTATENAME>Delhi</LEDSTATENAME>
            <LEDGSTREGDETAILS.LIST>
                <GSTIN>07ABCDE1234F1Z5</GSTIN>
            </LEDGSTREGDETAILS.LIST>
        </LEDGER>
        """
    )
    row = normalize_ledger_xml(supplier_node, ancestry)
    assert row is not None
    assert row["guid"] == "led-guid-1"
    assert row["master_id"] == 101
    assert row["alter_id"] == 205
    assert row["is_supplier"] is True
    assert row["is_customer"] is False
    assert row["gstin"] == "07ABCDE1234F1Z5"
    assert row["state"] == "Delhi"
    assert row["closing_balance"] == "-8750.00"

    debtor_node = ET.fromstring(
        """
        <LEDGER NAME="Apex Retail">
            <GUID>led-guid-2</GUID>
            <PARENT>Retail Debtors</PARENT>
            <ALTERID>99</ALTERID>
            <CLOSINGBALANCE>12500.50 Cr</CLOSINGBALANCE>
        </LEDGER>
        """
    )
    drow = normalize_ledger_xml(debtor_node, ancestry)
    assert drow is not None
    assert drow["is_supplier"] is False
    assert drow["is_customer"] is True
    assert drow["closing_balance"] == "12500.50"


def test_normalize_stock_item_extracts_hsn_gst_and_closing():
    item_node = ET.fromstring(
        """
        <STOCKITEM NAME="Cement">
            <GUID>item-guid-1</GUID>
            <PARENT>Construction</PARENT>
            <BASEUNITS>bags</BASEUNITS>
            <PHILIXAMASTERID>301</PHILIXAMASTERID>
            <PHILIXAALTERID>410</PHILIXAALTERID>
            <PHILIXACLOSINGQTY>30</PHILIXACLOSINGQTY>
            <PHILIXACLOSINGVALUE>-10500.00</PHILIXACLOSINGVALUE>
            <HSNDETAILS.LIST>
                <APPLICABLEFROM>20250401</APPLICABLEFROM>
                <HSNCODE>2523</HSNCODE>
            </HSNDETAILS.LIST>
            <GSTDETAILS.LIST>
                <STATEWISEDETAILS.LIST>
                    <RATEDETAILS.LIST>
                        <GSTRATEDUTYHEAD>CGST</GSTRATEDUTYHEAD>
                        <GSTRATE>14</GSTRATE>
                    </RATEDETAILS.LIST>
                    <RATEDETAILS.LIST>
                        <GSTRATEDUTYHEAD>SGST/UTGST</GSTRATEDUTYHEAD>
                        <GSTRATE>14</GSTRATE>
                    </RATEDETAILS.LIST>
                </STATEWISEDETAILS.LIST>
            </GSTDETAILS.LIST>
        </STOCKITEM>
        """
    )
    row = normalize_stock_item_xml(item_node)
    assert row is not None
    assert row["guid"] == "item-guid-1"
    assert row["base_unit"] == "bags"
    assert row["hsn_code"] == "2523"
    assert row["gst_rate"] == "28.00"
    assert row["closing_qty"] == "30.0000"
    assert row["closing_value"] == "-10500.00"


def test_normalize_voucher_handles_discount_bills_and_cancelled_flags():
    voucher_node = ET.fromstring(
        """
        <VOUCHER>
            <GUID>vch-guid-99</GUID>
            <MASTERID>555</MASTERID>
            <PHILIXAALTERID>901</PHILIXAALTERID>
            <DATE>20261115</DATE>
            <VOUCHERTYPENAME>Purchase</VOUCHERTYPENAME>
            <VOUCHERNUMBER>PUR-09</VOUCHERNUMBER>
            <REFERENCE>INV-900</REFERENCE>
            <PARTYLEDGERNAME>TimeNet</PARTYLEDGERNAME>
            <ISCANCELLED>No</ISCANCELLED>
            <ISOPTIONAL>No</ISOPTIONAL>
            <NARRATION>Laptops and monitors</NARRATION>
            <ALLINVENTORYENTRIES.LIST>
                <STOCKITEMNAME>Monitor 20</STOCKITEMNAME>
                <BILLEDQTY>10 Nos</BILLEDQTY>
                <RATE>8000.00/Nos</RATE>
                <AMOUNT>-75000.00</AMOUNT>
                <RATEDETAILS.LIST>
                    <GSTRATEDUTYHEAD>IGST</GSTRATEDUTYHEAD>
                    <GSTRATE>18</GSTRATE>
                </RATEDETAILS.LIST>
            </ALLINVENTORYENTRIES.LIST>
            <ALLLEDGERENTRIES.LIST>
                <LEDGERNAME>TimeNet</LEDGERNAME>
                <ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE>
                <AMOUNT>88500.00</AMOUNT>
                <BILLALLOCATIONS.LIST>
                    <NAME>INV-900-A</NAME>
                    <BILLTYPE>New Ref</BILLTYPE>
                    <BILLCREDITPERIOD>30 Days</BILLCREDITPERIOD>
                    <AMOUNT>50000.00</AMOUNT>
                </BILLALLOCATIONS.LIST>
                <BILLALLOCATIONS.LIST>
                    <NAME>INV-900-B</NAME>
                    <BILLTYPE>New Ref</BILLTYPE>
                    <BILLCREDITPERIOD>20261231</BILLCREDITPERIOD>
                    <AMOUNT>38500.00</AMOUNT>
                </BILLALLOCATIONS.LIST>
            </ALLLEDGERENTRIES.LIST>
            <ALLLEDGERENTRIES.LIST>
                <LEDGERNAME>Purchase GST</LEDGERNAME>
                <ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE>
                <AMOUNT>-75000.00</AMOUNT>
            </ALLLEDGERENTRIES.LIST>
        </VOUCHER>
        """
    )
    row = normalize_voucher_xml(
        voucher_node,
        ledger_guid_by_name={"TimeNet": "lg-timenet", "Purchase GST": "lg-purch"},
        ledger_group_by_name={"TimeNet": "Sundry Creditors", "Purchase GST": "Purchase Accounts"},
        item_guid_by_name={"Monitor 20": "it-mon"},
        item_unit_by_name={"Monitor 20": "Nos"},
    )
    assert row is not None
    assert row["guid"] == "vch-guid-99"
    assert row["alter_id"] == 901
    assert row["voucher_date"] == "2026-11-15"
    assert row["total_amount"] == "88500.00"
    assert row["party_ledger_guid"] == "lg-timenet"
    assert len(row["inventory_lines"]) == 1
    inv = row["inventory_lines"][0]
    assert inv["quantity"] == "10.0000"
    assert inv["amount"] == "75000.00"
    assert inv["discount_amount"] == "5000.00"
    assert inv["gst_rate"] == "18.00"
    assert len(row["ledger_lines"]) == 3
    assert row["ledger_lines"][0]["bill_ref_name"] == "INV-900-A"
    assert row["ledger_lines"][0]["due_date"] == "2026-12-15"
    assert row["ledger_lines"][1]["bill_ref_name"] == "INV-900-B"
    assert row["ledger_lines"][1]["due_date"] == "2026-12-31"


def test_validate_alter_sync_payload():
    assert validate_alter_sync_payload({"last_master_alter_id": 5, "last_voucher_alter_id": 10}) == {
        "last_master_alter_id": 5,
        "last_voucher_alter_id": 10,
        "as_of": None,
    }
    with pytest.raises(TallyError):
        validate_alter_sync_payload({"last_master_alter_id": -1})
    with pytest.raises(TallyError):
        validate_alter_sync_payload({"unknown": 1})


def test_sync_company_warehouse_skips_unbound_without_direct_fallback(monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.services.tally import tally_sync, tally_warehouse_sync

    @asynccontextmanager
    async def _unlocked(_company_id):
        yield True

    monkeypatch.setenv("PHILIXA_TALLY_ALLOW_LOCAL_READS", "0")
    monkeypatch.setattr(tally_sync, "company_lock", _unlocked)
    monkeypatch.setattr(tally_sync, "bound_device", AsyncMock(return_value=None))

    ensure_wm = AsyncMock()
    monkeypatch.setattr(tally_warehouse_sync, "_ensure_watermark", ensure_wm)

    company = SimpleNamespace(id="c1", organization_id="org1", name="Pilot Test", identity="id1")
    fake_db = SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock(), get=AsyncMock(return_value=None))

    res = asyncio.run(sync_company_warehouse(fake_db, company))
    assert res == {"status": "skipped", "reason": "device_required"}
    ensure_wm.assert_not_awaited()

    monkeypatch.setattr(tally_warehouse_sync, "_ensure_watermark", AsyncMock(return_value=SimpleNamespace(last_master_alter_id=0, last_voucher_alter_id=0)))
    fetch = AsyncMock(side_effect=[
        ({"max_master_alter_id": 1, "max_voucher_alter_id": 2}, []),
        ({}, []),
    ])
    monkeypatch.setattr(tally_warehouse_sync, "_fetch_verified_warehouse_pages", fetch)
    monkeypatch.setattr(tally_warehouse_sync, "upsert_warehouse_delta", AsyncMock(return_value={"vouchers": 0}))
    monkeypatch.setattr(tally_warehouse_sync, "reconcile_deleted_guids", AsyncMock(return_value={}))
    fake_db.get = AsyncMock(return_value=SimpleNamespace(last_reconciled_at=None))

    res_direct = asyncio.run(sync_company_warehouse(fake_db, company, allow_direct_fallback=True))
    assert res_direct["status"] == "synced"
    assert fetch.await_count == 2
    assert fetch.await_args_list[0].kwargs["use_bridge"] is False
