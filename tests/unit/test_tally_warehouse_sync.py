"""Unit tests for Tally incremental AlterID collection XML and pure warehouse normalizers."""
from __future__ import annotations

from xml.etree import ElementTree as ET

import pytest

from app.services.tally.tally_connector import TallyError, build_alter_collection_xml
from app.services.tally.tally_warehouse_sync import (
    build_group_ancestry,
    extract_company_gst_profile,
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


def test_normalize_ledger_3plus_nested_state_gst_type_and_lineage():
    groups = [
        ET.fromstring('<GROUP NAME="Fixed Assets"><PARENT>Primary</PARENT></GROUP>'),
        ET.fromstring('<GROUP NAME="Plant &amp; Machinery"><PARENT>Fixed Assets</PARENT></GROUP>'),
        ET.fromstring('<GROUP NAME="CNC Machines"><PARENT>Plant &amp; Machinery</PARENT></GROUP>'),
    ]
    ancestry = build_group_ancestry(groups)

    supplier = ET.fromstring(
        """
        <LEDGER NAME="Philixa GST TEST Supplier Local">
            <GUID>led-3plus-1</GUID>
            <PARENT>CNC Machines</PARENT>
            <STATENAME />
            <PARTYGSTIN>06ABCPF1234G1ZC</PARTYGSTIN>
            <LEDGSTREGDETAILS.LIST>
                <APPLICABLEFROM>20260401</APPLICABLEFROM>
                <GSTREGISTRATIONTYPE>Regular</GSTREGISTRATIONTYPE>
                <STATE>Haryana</STATE>
                <GSTIN>06ABCPF1234G1ZC</GSTIN>
            </LEDGSTREGDETAILS.LIST>
        </LEDGER>
        """
    )
    row = normalize_ledger_xml(supplier, ancestry)
    assert row is not None
    assert row["state"] == "Haryana"
    assert row["gstin"] == "06ABCPF1234G1ZC"
    assert row["gst_registration_type"] == "Regular"
    assert "|fixed assets|" in (row["group_lineage"] or "")
    assert "|plant & machinery|" in (row["group_lineage"] or "")
    assert "|cnc machines|" in (row["group_lineage"] or "")

    mailing_fallback = ET.fromstring(
        """
        <LEDGER NAME="Ramesh Garment">
            <GUID>led-3plus-2</GUID>
            <PARENT>Sundry Creditors</PARENT>
            <STATENAME />
            <LEDMAILINGDETAILS.LIST>
                <APPLICABLEFROM>20260401</APPLICABLEFROM>
                <STATE>Rajasthan</STATE>
            </LEDMAILINGDETAILS.LIST>
        </LEDGER>
        """
    )
    mrow = normalize_ledger_xml(mailing_fallback, ancestry)
    assert mrow is not None
    assert mrow["state"] == "Rajasthan"
    assert mrow["is_supplier"] is True


def test_extract_company_gst_profile_skips_empty_default_tax_unit():
    catalog = {
        "companies": [
            ET.fromstring(
                """
                <COMPANY NAME="Philixa Test">
                    <ISGSTON>Yes</ISGSTON>
                    <STATENAME>Haryana</STATENAME>
                    <COUNTRYNAME>India</COUNTRYNAME>
                    <BOOKSFROM>20260401</BOOKSFROM>
                </COMPANY>
                """
            )
        ],
        "tax_units": [
            ET.fromstring(
                """
                <TAXUNIT NAME="Default Tax Unit">
                    <STATENAME />
                    <GSTREGNUMBER />
                </TAXUNIT>
                """
            ),
            ET.fromstring(
                """
                <TAXUNIT NAME="Haryana Registration">
                    <STATENAME>Haryana</STATENAME>
                    <GSTREGNUMBER>06ABCPE1234F1ZF</GSTREGNUMBER>
                    <GSTREGISTRATIONTYPE>Regular</GSTREGISTRATIONTYPE>
                </TAXUNIT>
                """
            ),
        ],
    }
    profile = extract_company_gst_profile(catalog, "Philixa Test")
    assert profile["is_gst_on"] is True
    assert profile["company_gstin"] == "06ABCPE1234F1ZF"
    assert profile["company_state"] == "Haryana"
    assert profile["company_country"] == "India"
    assert profile["books_from"].isoformat() == "2026-04-01"
    assert len(profile["gst_registrations"]) == 1
    assert profile["gst_registrations"][0]["name"] == "Haryana Registration"


def test_normalize_stock_item_inherits_hsn_from_stock_group_and_company():
    sg_parent = ET.fromstring(
        """
        <STOCKGROUP NAME="Textiles">
            <PARENT>Primary</PARENT>
            <HSNDETAILS.LIST>
                <HSNCODE>5208</HSNCODE>
            </HSNDETAILS.LIST>
            <GSTDETAILS.LIST>
                <STATEWISEDETAILS.LIST>
                    <RATEDETAILS.LIST><GSTRATEDUTYHEAD>CGST</GSTRATEDUTYHEAD><GSTRATE>2.5</GSTRATE></RATEDETAILS.LIST>
                    <RATEDETAILS.LIST><GSTRATEDUTYHEAD>SGST/UTGST</GSTRATEDUTYHEAD><GSTRATE>2.5</GSTRATE></RATEDETAILS.LIST>
                </STATEWISEDETAILS.LIST>
            </GSTDETAILS.LIST>
        </STOCKGROUP>
        """
    )
    sg_child = ET.fromstring('<STOCKGROUP NAME="Cotton Range"><PARENT>Textiles</PARENT></STOCKGROUP>')
    company_node = ET.fromstring(
        """
        <COMPANY NAME="Majisa Textile">
            <HSNDETAILS.LIST><HSNCODE>9999</HSNCODE></HSNDETAILS.LIST>
        </COMPANY>
        """
    )
    stock_group_map = {"textiles": sg_parent, "cotton range": sg_child}

    item_group_inherited = ET.fromstring(
        """
        <STOCKITEM NAME="Cotton Fabric">
            <GUID>item-3plus-1</GUID>
            <PARENT>Cotton Range</PARENT>
            <BASEUNITS>mtr</BASEUNITS>
            <CLOSINGBALANCE>400 mtr</CLOSINGBALANCE>
            <HSNDETAILS.LIST>
                <SRCOFHSNDETAILS>As per Company/Stock Group</SRCOFHSNDETAILS>
                <HSNCODE />
            </HSNDETAILS.LIST>
        </STOCKITEM>
        """
    )
    row = normalize_stock_item_xml(item_group_inherited, stock_group_map=stock_group_map, company_node=company_node)
    assert row is not None
    assert row["hsn_code"] == "5208"
    assert row["gst_rate"] == "5.00"
    assert row["hsn_source"] == "stock_group"
    assert row["closing_qty"] == "400.0000"

    item_company_inherited = ET.fromstring(
        """
        <STOCKITEM NAME="Misc Fabric">
            <GUID>item-3plus-2</GUID>
            <PARENT>Primary</PARENT>
            <BASEUNITS>mtr</BASEUNITS>
            <HSNDETAILS.LIST>
                <SRCOFHSNDETAILS>As per Company/Stock Group</SRCOFHSNDETAILS>
                <HSNCODE />
            </HSNDETAILS.LIST>
        </STOCKITEM>
        """
    )
    crow = normalize_stock_item_xml(item_company_inherited, stock_group_map=stock_group_map, company_node=company_node)
    assert crow is not None
    assert crow["hsn_code"] == "9999"
    assert crow["hsn_source"] == "company"


def test_sync_company_warehouse_v11_device_uses_snapshot_fallback(monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.core import redis as redis_mod
    from app.services.tally import tally_sync, tally_warehouse_sync

    @asynccontextmanager
    async def _unlocked(_company_id):
        yield True

    class _FakeRedis:
        async def exists(self, key):
            return key.startswith("tally:online:")

        async def aclose(self):
            return None

    monkeypatch.setenv("PHILIXA_TALLY_ALLOW_LOCAL_READS", "0")
    monkeypatch.setattr(tally_sync, "company_lock", _unlocked)
    monkeypatch.setattr(tally_sync, "bound_device", AsyncMock(return_value=SimpleNamespace(id="dev1")))
    monkeypatch.setattr(redis_mod, "get_redis_client", AsyncMock(return_value=_FakeRedis()))

    snap = SimpleNamespace(catalog={"non_gst": False, "cost_centres_enabled": False}, collected_at=None, items=[])
    fake_db = SimpleNamespace(get=AsyncMock(return_value=snap), commit=AsyncMock(), rollback=AsyncMock())
    monkeypatch.setattr(tally_warehouse_sync, "_ensure_watermark", AsyncMock(return_value=SimpleNamespace(masters_synced_at=None, is_gst_on=None)))
    snap_sync = AsyncMock(return_value={"ledgers": 3, "stock_items": 2, "company_gst_updated": True})
    monkeypatch.setattr(tally_warehouse_sync, "sync_warehouse_from_snapshot", snap_sync)

    company = SimpleNamespace(id="c1", organization_id="org1", name="Majisa Textile", identity="id1")
    res = asyncio.run(sync_company_warehouse(fake_db, company))
    assert res["status"] == "masters_synced"
    assert res["reason"] == "snapshot_fallback_v11"
    snap_sync.assert_awaited_once()


def test_build_alter_collection_xml_emits_tallyprime_3plus_compute_parity():
    ledger_xml = build_alter_collection_xml("Ledger", "Philixa Test", min_alter_id=10)
    l_root = ET.fromstring(ledger_xml)
    l_computes = [el.text for el in l_root.findall(".//COMPUTE")]
    l_methods = [el.text for el in l_root.findall(".//NATIVEMETHOD")]
    assert "LedGSTRegDetails.*" in l_methods
    assert "LedMailingDetails.*" in l_methods
    assert any("PhilixaLedgerGSTIN" in c and "$LedGSTRegDetails[Last].GSTIN" in c for c in l_computes)
    assert any("PhilixaLedgerGSTType" in c and "$LedGSTRegDetails[Last].GSTREGISTRATIONTYPE" in c for c in l_computes)
    assert any("PhilixaLedgerState" in c and "$LedMailingDetails[Last].STATE" in c for c in l_computes)

    item_xml = build_alter_collection_xml("StockItem", "Philixa Test", min_alter_id=10)
    i_root = ET.fromstring(item_xml)
    i_computes = [el.text for el in i_root.findall(".//COMPUTE")]
    assert any("PhilixaEffectiveHSN" in c and "$$GetInfoFromHierarchy" in c for c in i_computes)
    assert any("PhilixaEffectiveRate" in c and "$$GetInfoFromHierarchy" in c for c in i_computes)

    comp_ledger = ET.fromstring(
        """
        <LEDGER NAME="Jaipur Mills">
            <GUID>led-comp-1</GUID>
            <PARENT>Sundry Creditors</PARENT>
            <PHILIXALEDGERGSTIN>08ABCDE1234F1Z2</PHILIXALEDGERGSTIN>
            <PHILIXALEDGERGSTTYPE>Regular</PHILIXALEDGERGSTTYPE>
            <PHILIXALEDGERSTATE>Rajasthan</PHILIXALEDGERSTATE>
        </LEDGER>
        """
    )
    lrow = normalize_ledger_xml(comp_ledger)
    assert lrow is not None
    assert lrow["gstin"] == "08ABCDE1234F1Z2"
    assert lrow["gst_registration_type"] == "Regular"
    assert lrow["state"] == "Rajasthan"

    comp_item = ET.fromstring(
        """
        <STOCKITEM NAME="Cotton Fabric">
            <GUID>item-comp-1</GUID>
            <PARENT>Fabrics</PARENT>
            <BASEUNITS>mtr</BASEUNITS>
            <PHILIXAEFFECTIVEHSN>5208</PHILIXAEFFECTIVEHSN>
            <PHILIXAEFFECTIVERATE>5</PHILIXAEFFECTIVERATE>
        </STOCKITEM>
        """
    )
    irow = normalize_stock_item_xml(comp_item)
    assert irow is not None
    assert irow["hsn_code"] == "5208"
    assert irow["gst_rate"] == "5.00"
    assert irow["hsn_source"] == "item"
