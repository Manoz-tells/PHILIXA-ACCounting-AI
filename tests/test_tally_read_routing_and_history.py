"""End-to-end tests for Hinglish/Hindi/English/typo Tally read routing and honest reporting.

Tests flow through routes_business.command -> business_router.route -> WireRoute / resolve /
validate_evidence / dispatch -> domain readers (supplier_purchase_read, tally_suppliers,
tally_mcp_service, tally_stock). No live Tally writes or drafts are ever created.
"""
from __future__ import annotations

import copy
import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from xml.etree.ElementTree import fromstring

import pytest
from fastapi import HTTPException

from app.api.v1 import routes_business
from app.models.business_conversation import BusinessConversation
from app.models.business_route import BusinessRoute
from app.services.routing import business_router, intent_router, intent_router_model
from app.services.purchase import purchase_draft_service as drafts
from app.services.tally import supplier_purchase_read, tally_mcp_service, tally_stock, tally_suppliers, tally_sync as sync
from app.services.agent import task_agent_service as tasks
from app.services.routing.business_command_service import CommandRequest
from app.services.purchase.purchase_identity import master_fingerprint, master_identity
from app.services.tally.tally_connector import TallyError
from app.services.tally.tally_purchase_history import digest_query
from app.services.tally.tally_sync_protocol import serialize_catalog


COMPANY_ID = "1" * 32
CONV_ID = "2" * 32
DEVICE_ID = "d" * 32


class _ScalarResult:
    def __init__(self, items):
        self._items = items

    def all(self):
        return self._items


class _ChatReadDB:
    """In-memory async DB double supporting BusinessRoute persistence, scalar, scalars, and commits."""

    def __init__(self) -> None:
        self.routes: dict[str, BusinessRoute] = {}
        self.commits = 0
        self.rollbacks = 0
        self.scalars_override: list = []

    def _matches(self, row: object, stmt) -> bool:
        for criterion in getattr(stmt, "_where_criteria", ()):
            col = criterion.left.key
            val = getattr(row, col)
            op_name = criterion.operator.__name__
            if op_name == "eq":
                if val != criterion.right.value:
                    return False
            elif op_name == "in_op":
                if val not in criterion.right.value:
                    return False
            elif op_name == "is_":
                if val is not criterion.right.value:
                    return False
        return True

    def _matching_routes(self, stmt) -> list[BusinessRoute]:
        rows = [copy.copy(r) for r in self.routes.values() if self._matches(r, stmt)]
        rows.sort(key=lambda r: r.created_at, reverse=True)
        return [self.routes[r.id] for r in rows]

    async def scalar(self, stmt):
        desc = stmt.column_descriptions[0]
        if desc["entity"] is not BusinessRoute:
            return None
        rows = self._matching_routes(stmt)
        if not rows:
            return None
        expr = desc["expr"]
        return rows[0] if expr is BusinessRoute else getattr(rows[0], expr.key)

    async def scalars(self, stmt):
        desc = stmt.column_descriptions[0]
        if desc["entity"] is BusinessRoute:
            return _ScalarResult(self._matching_routes(stmt))
        if self.scalars_override:
            return self.scalars_override.pop(0)
        return _ScalarResult([])

    async def execute(self, stmt):
        table = getattr(stmt, "table", None)
        if table is not None and table.name == BusinessRoute.__tablename__:
            params = stmt.compile().params
            key = (params["organization_id"], params["user_id"], params["request_id"])
            if not any((r.organization_id, r.user_id, r.request_id) == key for r in self.routes.values()):
                row = BusinessRoute(
                    id=params["id"],
                    organization_id=params["organization_id"],
                    user_id=params["user_id"],
                    conversation_id=params.get("conversation_id"),
                    request_id=params["request_id"],
                    input_hash=params["input_hash"],
                    status=params["status"],
                    version=params["version"],
                    context_revision=params.get("context_revision"),
                    context_data=copy.deepcopy(params.get("context_data", {})),
                    decision=copy.deepcopy(params.get("decision", {})),
                    result=copy.deepcopy(params.get("result", {})),
                    telemetry=copy.deepcopy(params.get("telemetry", {})),
                    created_at=params["created_at"],
                    updated_at=params["updated_at"],
                )
                self.routes[row.id] = row
        return SimpleNamespace(scalar_one_or_none=lambda: None)

    async def get(self, model, ident, populate_existing=False):
        if model is BusinessRoute:
            return self.routes.get(ident)
        return None

    async def refresh(self, obj, with_for_update=False):
        return None

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1


def _principal(org_id: str = "org-1", user_id: str = "user-1", role: str = "admin") -> SimpleNamespace:
    return SimpleNamespace(organization_id=org_id, user_id=user_id, role=role, session_id="sess-1")


def _build_fixture_company_and_catalog():
    sharma = fromstring('<LEDGER NAME="Sharma Traders"><PARENT>Sundry Creditors</PARENT><GUID>sup-sharma</GUID></LEDGER>')
    timenet = fromstring('<LEDGER NAME="TimeNet"><PARENT>Sundry Creditors</PARENT><GUID>sup-timenet</GUID></LEDGER>')
    local_sup = fromstring('<LEDGER NAME="Philixa GST TEST Supplier Local"><PARENT>Sundry Creditors</PARENT><GUID>sup-local</GUID></LEDGER>')
    inter_sup = fromstring('<LEDGER NAME="Philixa GST TEST Supplier Interstate"><PARENT>Sundry Creditors</PARENT><GUID>sup-inter</GUID></LEDGER>')
    cement = fromstring('<STOCKITEM NAME="Cement"><GUID>item-cement</GUID><BASEUNITS>bags</BASEUNITS><CLOSINGBALANCE>50 bags</CLOSINGBALANCE></STOCKITEM>')
    monitor = fromstring('<STOCKITEM NAME="LED Monitor"><GUID>item-mon</GUID><BASEUNITS>Nos</BASEUNITS><CLOSINGBALANCE>12 Nos</CLOSINGBALANCE></STOCKITEM>')
    goods18 = fromstring('<STOCKITEM NAME="Philixa GST TEST Goods18"><GUID>item-g18</GUID><BASEUNITS>bags</BASEUNITS><CLOSINGBALANCE>145 bags</CLOSINGBALANCE></STOCKITEM>')
    goods5 = fromstring('<STOCKITEM NAME="Philixa GST TEST Goods5"><GUID>item-g5</GUID><BASEUNITS>bags</BASEUNITS><CLOSINGBALANCE>23 bags</CLOSINGBALANCE></STOCKITEM>')

    catalog = {
        "non_gst": False,
        "cost_centres_enabled": False,
        "groups": [fromstring('<GROUP NAME="Sundry Creditors"><PARENT>Current Liabilities</PARENT></GROUP>')],
        "ledgers": [sharma, timenet, local_sup, inter_sup],
        "items": [cement, monitor, goods18, goods5],
        "units": [],
        "godowns": [],
    }
    company = SimpleNamespace(id=COMPANY_ID, name="Philixa Test", identity="native-philixa-test", device_id=DEVICE_ID)
    device = SimpleNamespace(id=DEVICE_ID, organization_id="org-1", revoked=False, credential_hash="cred-1")
    return company, device, catalog, {
        "Sharma Traders": sharma,
        "TimeNet": timenet,
        "Philixa GST TEST Supplier Local": local_sup,
        "Philixa GST TEST Supplier Interstate": inter_sup,
        "Cement": cement,
        "LED Monitor": monitor,
        "Philixa GST TEST Goods18": goods18,
        "Philixa GST TEST Goods5": goods5,
    }


def _make_record(sup_el, item_el, *, voucher_id: str, entry_date: str, qty: str, unit: str, rate: str, amount: str, invoice_number: str):
    return {
        "voucher_id": voucher_id,
        "alteration_id": "1",
        "invoice_number": invoice_number,
        "entry_date": entry_date,
        "supplier": sup_el.attrib["NAME"],
        "supplier_id": master_identity(sup_el),
        "supplier_fingerprint": master_fingerprint(sup_el),
        "item": item_el.attrib["NAME"],
        "item_id": master_identity(item_el),
        "item_fingerprint": master_fingerprint(item_el),
        "quantity": qty,
        "unit": unit,
        "rate": rate,
        "amount": amount,
        "discount": "0",
    }


def _patch_common_router(monkeypatch: pytest.MonkeyPatch, company, catalog, snapshot_age_minutes: int = 1, wire_fn=None):
    snapshot = SimpleNamespace(
        collected_at=sync.now() - timedelta(minutes=snapshot_age_minutes),
        catalog=serialize_catalog(catalog),
    )
    conversation = BusinessConversation(
        id=CONV_ID,
        organization_id="org-1",
        user_id="user-1",
        revision=0,
        messages=[],
        created_at=sync.now(),
        updated_at=sync.now(),
    )

    async def fake_scoped_conv(db, principal, conversation_id, lock=False):
        return conversation

    async def fake_company_for(db, principal, company_id):
        if company_id != company.id or principal.organization_id != "org-1":
            raise HTTPException(404, "Company not found")
        return company

    monkeypatch.setenv("PHILIXA_INTENT_ROUTER_ENABLED", "1")
    monkeypatch.setenv("PHILIXA_TASK_AGENT_ENABLED", "1")
    monkeypatch.setattr("app.jobs.task_agent_jobs.principal_for", AsyncMock(return_value=_principal()))
    monkeypatch.setattr("app.services.routing.business_conversation_service.scoped_conversation", fake_scoped_conv)
    monkeypatch.setattr(drafts, "company_for", fake_company_for)
    monkeypatch.setattr(drafts, "list_companies", AsyncMock(return_value={"companies": [{"id": company.id, "name": company.name}]}))
    monkeypatch.setattr(sync, "saved_snapshot", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(sync, "bound_device", AsyncMock())
    monkeypatch.setattr(business_router, "reserve_model", AsyncMock())
    monkeypatch.setattr(tasks, "create", AsyncMock(side_effect=AssertionError("Read query must never create an AgentTask")))
    monkeypatch.setattr(tasks, "resume", AsyncMock(side_effect=AssertionError("Read query must never resume/mutate an AgentTask")))

    # Mock AI transport ONLY so real WireRoute + resolve() + validate_evidence() always run.
    settings = SimpleNamespace(ai_api_key="synthetic-key", groq_api_key=None, ai_economy_model="openai/gpt-oss-20b")
    monkeypatch.setattr(intent_router_model, "ready", lambda: True)
    monkeypatch.setattr(intent_router_model, "get_settings", lambda: settings)
    monkeypatch.setattr(intent_router_model, "GroqProvider", lambda s: SimpleNamespace(base_url="https://api.groq.com/openai/v1/chat/completions"))
    monkeypatch.setattr(intent_router_model.groq_gateway, "enabled", lambda: True)
    monkeypatch.setattr("app.ai.engine_manager.get_active_engine", AsyncMock(return_value="groq"))

    if wire_fn is not None:
        def _fake_post(url, body, headers, **kw):
            payload = json.loads(body["messages"][-1]["content"])
            wire_dict = wire_fn(payload["current_message"], payload["context"])
            return {
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(wire_dict)}}],
                "usage": {"total_tokens": 90},
            }

        monkeypatch.setattr(intent_router_model, "_post_json", _fake_post)

    return conversation, snapshot


@pytest.mark.asyncio
async def test_original_repro_kaunsa_stock_kis_se_kharida_returns_grouped_purchase_history_not_supplier_directory(
    monkeypatch: pytest.MonkeyPatch,
):
    """Exact bug repro: 'Kaunsa stock humne kis se kharida tha?' & Hinglish typos route through
    routes_business.command -> purchase_history_read (NOT supplier_read directory) and group items by supplier.
    """
    company, _, catalog, els = _build_fixture_company_and_catalog()
    sharma, timenet, local_sup = els["Sharma Traders"], els["TimeNet"], els["Philixa GST TEST Supplier Local"]
    cement, monitor, goods18 = els["Cement"], els["LED Monitor"], els["Philixa GST TEST Goods18"]

    today_iso = sync.now().astimezone(ZoneInfo("Asia/Kolkata")).date().isoformat()
    records_by_supplier = {
        "Sharma Traders": [_make_record(sharma, cement, voucher_id="v1", entry_date=today_iso, qty="25", unit="bags", rate="350", amount="8750", invoice_number="SH-1")],
        "TimeNet": [_make_record(timenet, monitor, voucher_id="v2", entry_date=today_iso, qty="12", unit="Nos", rate="7600", amount="91200", invoice_number="TN-24")],
        "Philixa GST TEST Supplier Local": [_make_record(local_sup, goods18, voucher_id="v3", entry_date=today_iso, qty="4", unit="bags", rate="100", amount="400", invoice_number="LC-1")],
        "Philixa GST TEST Supplier Interstate": [],
    }

    async def fake_op(db, comp, kind, **kw):
        assert kind == "purchase_history_read"
        sup = kw["payload"]["supplier"]
        recs = records_by_supplier[sup]
        binding = {"company": comp.name, "identity": comp.identity, "query": digest_query(kw["payload"])}
        if "page" in kw:
            return {**binding, "generation": "a" * 32, "page": 0, "records": recs}
        manifest = {
            **binding,
            "generation": "a" * 32,
            "complete": True,
            "collected_at": sync.now().isoformat(),
            "count": len(recs),
            "hashes": [hashlib.sha256(json.dumps(recs, sort_keys=True).encode()).hexdigest()] if recs else [],
        }
        if sup == "Philixa GST TEST Supplier Interstate":
            manifest["complete"] = False
            manifest["issues"] = ["Discounted historical line needs review."]
        return manifest

    def wire_fn(msg, ctx):
        return {
            "intent": "supplier_query",
            "supplier_question": {"data": "purchases", "quote": msg},
            "party_name": None,
            "item_name": None,
            "context_relation": "standalone",
        }

    _patch_common_router(monkeypatch, company, catalog, wire_fn=wire_fn)
    monkeypatch.setattr(sync, "operation", fake_op)
    monkeypatch.setattr(tally_suppliers, "read_suppliers", AsyncMock(side_effect=AssertionError("Must not call supplier directory")))

    db = _ChatReadDB()
    for prompt in ("Kaunsa stock humne kis se kharida tha?", "kon sa stock hamne kise kharid thaa"):
        res = await routes_business.command(
            CommandRequest(text=prompt, request_id=secrets.token_hex(16), conversation_id=CONV_ID),
            _principal(),
            db,
        )
        assert res["status"] == "completed"
        assert res["response_kind"] == "purchase_history"
        assert res["company"] == "Philixa Test"
        assert res["total_amount"] == "100350"
        assert res["supplier_totals"] == {
            "Philixa GST TEST Supplier Local": "400",
            "Sharma Traders": "8750",
            "TimeNet": "91200",
        }
        assert "Aapke paas kul" not in res["response"]
        assert "Tally live suppliers" not in res["response"]
        assert "Philixa Test" in res["response"]
        assert "default 180 din window" in res["response"]
        assert "Sharma Traders" in res["response"]
        assert "Cement" in res["response"] and "8750" in res["response"]
        assert "TimeNet" in res["response"]
        assert "LED Monitor" in res["response"] and "91200" in res["response"]
        assert "Partial coverage warning" in res["response"]
        assert "Philixa GST TEST Supplier Interstate" in res["response"]
        assert not res["history_complete"]
        assert "task_id" not in res


@pytest.mark.asyncio
async def test_named_supplier_item_filter_typos_and_directory_vs_stock_queries(monkeypatch: pytest.MonkeyPatch):
    """Verify Sharma Traders, Sarma typo, Cement suppliers, Cemnt typo, stock balance, and supplier directory."""
    company, device, catalog, els = _build_fixture_company_and_catalog()
    sharma, timenet = els["Sharma Traders"], els["TimeNet"]
    cement, monitor = els["Cement"], els["LED Monitor"]
    today_iso = sync.now().astimezone(ZoneInfo("Asia/Kolkata")).date().isoformat()

    recs_map = {
        "Sharma Traders": [_make_record(sharma, cement, voucher_id="v1", entry_date=today_iso, qty="10", unit="bags", rate="350", amount="3500", invoice_number="INV-1")],
        "TimeNet": [_make_record(timenet, monitor, voucher_id="v2", entry_date=today_iso, qty="2", unit="Nos", rate="7600", amount="15200", invoice_number="INV-2")],
        "Philixa GST TEST Supplier Local": [],
        "Philixa GST TEST Supplier Interstate": [],
    }

    async def fake_op(db, comp, kind, **kw):
        sup = kw["payload"]["supplier"]
        recs = recs_map[sup]
        binding = {"company": comp.name, "identity": comp.identity, "query": digest_query(kw["payload"])}
        if "page" in kw:
            return {**binding, "generation": "b" * 32, "page": 0, "records": recs}
        return {
            **binding,
            "generation": "b" * 32,
            "complete": True,
            "collected_at": sync.now().isoformat(),
            "count": len(recs),
            "hashes": [hashlib.sha256(json.dumps(recs, sort_keys=True).encode()).hexdigest()] if recs else [],
        }

    def wire_fn(msg, ctx):
        low = msg.casefold()
        if "pad" in low or "stock" in low:
            return {"intent": "stock_read", "item_name": "Cement", "context_relation": "standalone"}
        if "suppliers kaun" in low:
            return {"intent": "supplier_query", "supplier_question": {"data": "list", "quote": msg}, "context_relation": "standalone"}
        if "sarma" in low:
            return {"intent": "supplier_query", "party_name": "Sarma Traders", "supplier_question": {"data": "purchases", "quote": msg}, "context_relation": "standalone"}
        if "sharma" in low:
            return {"intent": "supplier_query", "party_name": "Sharma Traders", "supplier_question": {"data": "purchases", "quote": msg}, "context_relation": "standalone"}
        if "cemnt" in low:
            return {"intent": "supplier_query", "item_name": "Cemnt", "supplier_question": {"data": "purchases", "quote": msg}, "context_relation": "standalone"}
        return {"intent": "supplier_query", "item_name": "Cement", "supplier_question": {"data": "purchases", "quote": msg}, "context_relation": "standalone"}

    _, snapshot = _patch_common_router(monkeypatch, company, catalog, wire_fn=wire_fn)
    snapshot.items = [{"item": "Cement", "quantity": "50", "unit": "bags", "raw_quantity": "50 bags"}]
    snapshot.as_of = today_iso
    monkeypatch.setattr(sync, "operation", fake_op)
    monkeypatch.setattr(tally_stock, "resolve_scope", AsyncMock(return_value=[company]))
    monkeypatch.setattr(
        "app.services.tally.tally_bridge.request_job",
        AsyncMock(
            return_value={
                "company": company.name,
                "identity": company.identity,
                "as_of": today_iso,
                "items": [{"item": "Cement", "quantity": "50", "unit": "bags", "raw_quantity": "50 bags"}],
            }
        ),
    )
    monkeypatch.setattr(sync, "stock_projection", AsyncMock(return_value={"pending_quantity": "0", "expected_quantity": "50", "sync_status": "ok"}))
    monkeypatch.setattr(tally_suppliers, "resolve_scope", AsyncMock(return_value=[company]))
    monkeypatch.setattr(tally_suppliers, "refresh_company", AsyncMock(return_value=True))
    monkeypatch.setattr(tally_suppliers, "saved_snapshot", AsyncMock(return_value=snapshot))

    db = _ChatReadDB()

    async def stock_db_get(model, ident, populate_existing=False):
        if model is BusinessRoute:
            return db.routes.get(ident)
        if model is tally_stock.TallyDevice:
            return device
        return None

    db.get = stock_db_get

    # 1. Named supplier & typo
    for msg in ("Sharma Traders se kya kharida?", "Sarma Traders se kya kharida?"):
        res = await routes_business.command(CommandRequest(text=msg, request_id=secrets.token_hex(16)), _principal(), db)
        assert res["history_complete"] is True
        assert res["supplier"] == "Sharma Traders"
        assert "Cement" in res["response"] and "3500" in res["response"]

    # 2. Item-to-suppliers & typo -> excludes unrelated TimeNet monitor purchases
    for msg in ("Cement hum kis kis se kharidte hain?", "Cemnt hum kis kis se kharidte hain?"):
        res = await routes_business.command(CommandRequest(text=msg, request_id=secrets.token_hex(16)), _principal(), db)
        assert res["history_complete"] is True
        assert res["item_name"] == "Cement"
        assert "Sharma Traders" in res["response"]
        assert "TimeNet" not in res["response"]

    # 3. Stock balance (live) and offline saved fallback
    stock_res = await routes_business.command(CommandRequest(text="Abhi Cement kitna pada hai?", request_id=secrets.token_hex(16)), _principal(), db)
    assert stock_res["response_kind"] == "domain_read"
    assert "Cement — 50 bags" in stock_res["response"]
    assert "Yeh raha aapka live Tally stock" in stock_res["response"]

    monkeypatch.setattr("app.services.tally.tally_bridge.request_job", AsyncMock(side_effect=TallyError("Helper offline")))
    saved_stock = await routes_business.command(CommandRequest(text="Abhi Cement kitna pada hai?", request_id=secrets.token_hex(16)), _principal(), db)
    assert saved_stock["data_source"] == "saved"
    assert "Last synced:" in saved_stock["response"]

    # 4. Supplier directory
    dir_res = await routes_business.command(CommandRequest(text="Hamare suppliers kaun hain?", request_id=secrets.token_hex(16)), _principal(), db)
    assert dir_res["response_kind"] == "domain_read"
    assert "4 suppliers" in dir_res["response"]


@pytest.mark.asyncio
async def test_item_wise_sales_limitation_and_followup_last_month_flow(monkeypatch: pytest.MonkeyPatch):
    """'Is mahine kaun sa item kitna bika?' discloses monthly-only get_sales_register limitation, and
    'Aur pichhle mahine?' carries forward report/history filters with validated previous-month dates.
    """
    company, device, catalog, els = _build_fixture_company_and_catalog()
    sharma, cement = els["Sharma Traders"], els["Cement"]

    base_dt = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
    clock = [base_dt]

    def tick_now():
        clock[0] += timedelta(seconds=1)
        return clock[0]

    monkeypatch.setattr(tasks, "now", tick_now)
    monkeypatch.setattr(sync, "now", lambda: clock[0])

    # First test item-wise sales + follow-up last month via MCP read_report
    monkeypatch.setenv("PHILIXA_MCP_READ_ENABLED", "1")
    monkeypatch.setattr(tally_mcp_service, "resolve_scope", AsyncMock(return_value=[company]))
    monkeypatch.setattr(
        tally_mcp_service,
        "request_job",
        AsyncMock(
            return_value={
                "company": company.name,
                "identity": company.identity,
                "tool": "get_sales_register",
                "commit": tally_mcp_service.PIN,
                "backend": "mcp",
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps({"rows": [{"Month": "November 2026", "Total Sales": "45000.00"}]}),
                        }
                    ]
                },
            }
        ),
    )

    def wire_sales(msg, ctx):
        low = msg.casefold()
        if "pichhle mahine" in low:
            lr = ctx.get("last_read") or {}
            if lr.get("intent") == "report_read":
                return {
                    "intent": "report_read",
                    "report": lr["report"],
                    "detail_level": lr.get("detail_level"),
                    "time_period": {"kind": "previous_month", "quote": "pichhle mahine"},
                    "context_relation": "standalone",
                }
            if lr.get("intent") == "purchase_history_read":
                return {
                    "intent": "supplier_query",
                    "party_name": lr.get("party_name"),
                    "item_name": lr.get("item_name"),
                    "supplier_question": {"data": "purchases", "quote": "pichhle mahine"},
                    "time_period": {"kind": "previous_month", "quote": "pichhle mahine"},
                    "context_relation": "standalone",
                }
            return {"intent": "clarification", "clarification": "Kis report ka data chahiye?", "context_relation": "unclear"}
        if "bika" in low:
            return {
                "intent": "report_read",
                "report": "get_sales_register",
                "detail_level": "item_wise",
                "time_period": {"kind": "current_month", "quote": "Is mahine"},
                "context_relation": "standalone",
            }
        return {
            "intent": "supplier_query",
            "party_name": "Sharma Traders",
            "supplier_question": {"data": "purchases", "quote": msg},
            "context_relation": "standalone",
        }

    _patch_common_router(monkeypatch, company, catalog, wire_fn=wire_sales)
    db = _ChatReadDB()
    db.get = AsyncMock(side_effect=lambda model, ident, populate_existing=False: device if ident == DEVICE_ID else db.routes.get(ident))

    # Override membership checks inside read_report via patched request_job -> also mock db.get for User/Org/Membership
    from app.models.organization_membership import OrganizationMembership
    from app.models.organization import Organization
    from app.models.user import User

    async def fake_db_get(model, ident, populate_existing=False):
        if model is BusinessRoute:
            return db.routes.get(ident)
        if model is tally_mcp_service.TallyDevice:
            return device
        if model is OrganizationMembership:
            return SimpleNamespace(status="active", role="admin")
        if model is User:
            return SimpleNamespace(is_active=True)
        if model is Organization:
            return SimpleNamespace(is_active=True)
        return None

    db.get = fake_db_get

    # Unclear fresh follow-up without prior context -> clarify
    unclear = await routes_business.command(
        CommandRequest(text="Aur pichhle mahine?", request_id=secrets.token_hex(16), conversation_id=CONV_ID),
        _principal(),
        db,
    )
    assert unclear["response_kind"] == "routing_clarification"

    # Turn 1: Is mahine kaun sa item kitna bika?
    sales_now = await routes_business.command(
        CommandRequest(text="Is mahine kaun sa item kitna bika?", request_id=secrets.token_hex(16), conversation_id=CONV_ID),
        _principal(),
        db,
    )
    assert sales_now["status"] == "completed"
    assert sales_now["detail_limitation"] == "item_wise_sales_unavailable"
    assert sales_now["period"]["from_date"] == "2026-11-01"
    assert sales_now["period"]["to_date"] == "2026-11-29"
    assert "Item-wise sales breakdown is Tally connector mein available nahi hai" in sales_now["response"]
    assert "45000.00" in sales_now["response"]

    # Turn 2: Aur pichhle mahine? -> carries get_sales_register + detail_level='item_wise' for Oct 2026
    sales_prev = await routes_business.command(
        CommandRequest(text="Aur pichhle mahine?", request_id=secrets.token_hex(16), conversation_id=CONV_ID),
        _principal(),
        db,
    )
    assert sales_prev["period"]["from_date"] == "2026-10-01"
    assert sales_prev["period"]["to_date"] == "2026-10-31"
    assert sales_prev["detail_limitation"] == "item_wise_sales_unavailable"

    # Also verify disabled / offline MCP still discloses item-wise sales unavailability clearly
    monkeypatch.setenv("PHILIXA_MCP_READ_ENABLED", "0")
    disabled_sales = await routes_business.command(
        CommandRequest(text="Is mahine kaun sa item kitna bika?", request_id=secrets.token_hex(16), conversation_id=CONV_ID),
        _principal(),
        db,
    )
    assert disabled_sales["status"] == "needs_input"
    assert disabled_sales["detail_limitation"] == "item_wise_sales_unavailable"
    assert "Company: Philixa Test" in disabled_sales["response"]
    assert company.identity not in disabled_sales["response"]
    assert "Item-wise sales breakdown is Tally connector mein available nahi hai" in disabled_sales["response"]

    monkeypatch.setenv("PHILIXA_MCP_READ_ENABLED", "1")
    monkeypatch.setattr(tally_mcp_service, "request_job", AsyncMock(side_effect=TallyError("offline")))
    offline_sales = await routes_business.command(
        CommandRequest(text="Is mahine kaun sa item kitna bika?", request_id=secrets.token_hex(16), conversation_id=CONV_ID),
        _principal(),
        db,
    )
    assert offline_sales["status"] == "needs_input"
    assert offline_sales["data_source"] == "unavailable"
    assert "Company: Philixa Test" in offline_sales["response"]
    assert company.identity not in offline_sales["response"]
    assert offline_sales["detail_limitation"] == "item_wise_sales_unavailable"

    # Turn 3 -> Turn 4: Named supplier -> Aur pichhle mahine?
    oct_rec = _make_record(sharma, cement, voucher_id="v-oct", entry_date="2026-10-15", qty="8", unit="bags", rate="340", amount="2720", invoice_number="OCT-1")

    async def fake_hist_op(db_arg, comp, kind, **kw):
        binding = {"company": comp.name, "identity": comp.identity, "query": digest_query(kw["payload"])}
        recs = [oct_rec] if kw["payload"]["from_date"] == "2026-10-01" else []
        if "page" in kw:
            return {**binding, "generation": "c" * 32, "page": 0, "records": recs}
        return {
            **binding,
            "generation": "c" * 32,
            "complete": True,
            "collected_at": clock[0].isoformat(),
            "count": len(recs),
            "hashes": [hashlib.sha256(json.dumps(recs, sort_keys=True).encode()).hexdigest()] if recs else [],
        }

    monkeypatch.setattr(sync, "operation", fake_hist_op)
    p1 = await routes_business.command(
        CommandRequest(text="Sharma Traders se kya kharida?", request_id=secrets.token_hex(16), conversation_id=CONV_ID),
        _principal(),
        db,
    )
    assert p1["supplier"] == "Sharma Traders"

    with patch.object(supplier_purchase_read, "datetime") as mock_dt:
        mock_dt.now.return_value = base_dt
        mock_dt.fromisoformat = datetime.fromisoformat
        p2 = await routes_business.command(
            CommandRequest(text="Aur pichhle mahine?", request_id=secrets.token_hex(16), conversation_id=CONV_ID),
            _principal(),
            db,
        )
    assert p2["supplier"] == "Sharma Traders"
    assert p2["period"]["from_date"] == "2026-10-01"
    assert p2["period"]["to_date"] == "2026-10-31"
    assert "2720" in p2["response"]


@pytest.mark.asyncio
async def test_offline_stale_partial_ambiguous_zero_and_permission_guards(monkeypatch: pytest.MonkeyPatch):
    """Cover offline + empty DB, offline + stale snapshot + cached DB, partial discounted history,
    ambiguous supplier/item clarification, confirmed zero records, and company permission checks.
    """
    company, _, catalog, els = _build_fixture_company_and_catalog()
    sharma, cement = els["Sharma Traders"], els["Cement"]

    async def fake_company_for(db, principal, company_id):
        if company_id != company.id or principal.organization_id != "org-1":
            raise HTTPException(403, "Forbidden company")
        return company

    monkeypatch.setattr(drafts, "company_for", fake_company_for)
    monkeypatch.setattr(sync, "bound_device", AsyncMock())

    # 1. Permission boundary: cross-org blocked immediately
    with pytest.raises(HTTPException) as perm_exc:
        await supplier_purchase_read.read(_ChatReadDB(), _principal(org_id="other-org"), company.id)
    assert perm_exc.value.status_code == 403

    # 2. Offline + stale snapshot + empty DB -> unavailable (never claims zero purchases)
    stale_snapshot = SimpleNamespace(collected_at=sync.now() - timedelta(hours=3), catalog=serialize_catalog(catalog))
    monkeypatch.setattr(sync, "saved_snapshot", AsyncMock(return_value=stale_snapshot))
    monkeypatch.setattr(sync, "capture_snapshot", AsyncMock(side_effect=TallyError("connector offline")))
    offline_empty = await supplier_purchase_read.read(_ChatReadDB(), _principal(), company.id)
    assert offline_empty["data_source"] == "unavailable"
    assert offline_empty["history_complete"] is False
    assert "purchase record nahi mila" not in offline_empty["response"]

    # 3. Offline + stale snapshot + cached PurchaseHistoryCache -> returns saved/cached with stale notice
    fresh_snapshot = SimpleNamespace(collected_at=sync.now(), catalog=serialize_catalog(catalog))
    cache_rec = {
        "voucher_id": "v-cache",
        "entry_date": sync.now().date().isoformat(),
        "supplier": "Sharma Traders",
        "item": "Cement",
        "quantity": "5",
        "unit": "bags",
        "rate": "350",
        "amount": "1750",
        "invoice_number": "INV-C",
    }
    db_cached = _ChatReadDB()
    db_cached.scalars_override = [
        _ScalarResult([SimpleNamespace(query={"supplier": "Sharma Traders"}, data={"records": [cache_rec]}, collected_at=sync.now() - timedelta(hours=2))]),
        _ScalarResult([]),
    ]
    monkeypatch.setattr(sync, "operation", AsyncMock(side_effect=TallyError("http_unreachable")))
    monkeypatch.setattr(sync, "saved_snapshot", AsyncMock(return_value=fresh_snapshot))
    cached_res = await supplier_purchase_read.read(db_cached, _principal(), company.id, supplier=None)
    assert cached_res["data_source"] == "cached"
    assert cached_res["history_complete"] is False
    assert "Saved/Cached verified records" in cached_res["response"]
    assert "1750" in cached_res["response"]

    # 4. Partial discounted manifest with valid non-discounted rows -> keeps valid rows + warns partial
    valid_rec = _make_record(sharma, cement, voucher_id="v-live", entry_date=sync.now().date().isoformat(), qty="10", unit="bags", rate="350", amount="3500", invoice_number="SH-9")

    async def partial_op(db_arg, comp, kind, **kw):
        binding = {"company": comp.name, "identity": comp.identity, "query": digest_query(kw["payload"])}
        if "page" in kw:
            return {**binding, "generation": "e" * 32, "page": 0, "records": [valid_rec]}
        return {
            **binding,
            "generation": "e" * 32,
            "complete": False,
            "issues": ["Discounted historical line needs review."],
            "collected_at": sync.now().isoformat(),
            "count": 1,
            "hashes": [hashlib.sha256(json.dumps([valid_rec], sort_keys=True).encode()).hexdigest()],
        }

    monkeypatch.setattr(sync, "operation", partial_op)
    part_res = await supplier_purchase_read.read(_ChatReadDB(), _principal(), company.id, supplier="Sharma Traders")
    assert part_res["status"] == "completed"
    assert part_res["history_complete"] is False
    assert part_res["partial_suppliers"] == {"Sharma Traders": ["Discounted historical line needs review."]}
    assert "3500" in part_res["response"]
    assert "Partial coverage warning" in part_res["response"]

    # 5. Ambiguous item ('Goods' matches Goods5 & Goods18) & ambiguous supplier ('Sharma') -> one clarification, 0 Tally ops
    op_spy = AsyncMock(side_effect=AssertionError("Ambiguous name must not trigger voucher scan"))
    monkeypatch.setattr(sync, "operation", op_spy)
    ambig_item = await supplier_purchase_read.read(_ChatReadDB(), _principal(), company.id, item_name="Goods")
    assert ambig_item["needs_clarification"] is True
    assert {c["name"] for c in ambig_item["tally_choices"]} == {"Philixa GST TEST Goods18", "Philixa GST TEST Goods5"}

    catalog_two_sharma = copy.deepcopy(catalog)
    catalog_two_sharma["ledgers"].append(fromstring('<LEDGER NAME="Sharma Cement"><PARENT>Sundry Creditors</PARENT><GUID>sup-sc</GUID></LEDGER>'))
    monkeypatch.setattr(sync, "saved_snapshot", AsyncMock(return_value=SimpleNamespace(collected_at=sync.now(), catalog=serialize_catalog(catalog_two_sharma))))
    ambig_sup = await supplier_purchase_read.read(_ChatReadDB(), _principal(), company.id, supplier="Sharma")
    assert ambig_sup["needs_clarification"] is True
    assert {c["name"] for c in ambig_sup["tally_choices"]} == {"Sharma Traders", "Sharma Cement"}

    # 6. Complete confirmed zero records -> explicitly allowed to state zero for verified period
    async def zero_complete_op(db_arg, comp, kind, **kw):
        binding = {"company": comp.name, "identity": comp.identity, "query": digest_query(kw["payload"])}
        return {**binding, "generation": "f" * 32, "complete": True, "collected_at": sync.now().isoformat(), "count": 0, "hashes": []}

    monkeypatch.setattr(sync, "saved_snapshot", AsyncMock(return_value=fresh_snapshot))
    monkeypatch.setattr(sync, "operation", zero_complete_op)
    zero_res = await supplier_purchase_read.read(_ChatReadDB(), _principal(), company.id, supplier="Sharma Traders")
    assert zero_res["history_complete"] is True
    assert zero_res["history_count"] == 0
    assert "verified period" in zero_res["response"]


@pytest.mark.asyncio
async def test_all_supplier_per_supplier_timeout_preserves_other_suppliers_and_bounds_recent_lines(
    monkeypatch: pytest.MonkeyPatch,
):
    """Per-supplier timeout during all-supplier read must keep remaining suppliers, reconcile DB fallback
    for the timed-out supplier, and bound displayed recent voucher lines to 10 while keeping history_records.
    """
    company, _, catalog, els = _build_fixture_company_and_catalog()
    sharma, timenet = els["Sharma Traders"], els["TimeNet"]
    cement, monitor = els["Cement"], els["LED Monitor"]
    today_iso = sync.now().astimezone(ZoneInfo("Asia/Kolkata")).date().isoformat()

    async def fake_company_for(db, principal, company_id):
        return company

    monkeypatch.setattr(drafts, "company_for", fake_company_for)
    monkeypatch.setattr(sync, "bound_device", AsyncMock())
    monkeypatch.setattr(sync, "saved_snapshot", AsyncMock(return_value=SimpleNamespace(collected_at=sync.now(), catalog=serialize_catalog(catalog))))

    sharma_recs = [
        _make_record(sharma, cement, voucher_id=f"vs-{i}", entry_date=today_iso, qty="2", unit="bags", rate="350", amount="700", invoice_number=f"SH-{i}")
        for i in range(6)
    ]
    timenet_recs = [
        _make_record(timenet, monitor, voucher_id=f"vt-{i}", entry_date=today_iso, qty="1", unit="Nos", rate="7600", amount="7600", invoice_number=f"TN-{i}")
        for i in range(6)
    ]

    async def partial_timeout_op(db_arg, comp, kind, **kw):
        sup = kw["payload"]["supplier"]
        if sup == "Philixa GST TEST Supplier Local":
            raise TimeoutError("slow supplier")
        recs = sharma_recs if sup == "Sharma Traders" else timenet_recs if sup == "TimeNet" else []
        binding = {"company": comp.name, "identity": comp.identity, "query": digest_query(kw["payload"])}
        if "page" in kw:
            return {**binding, "generation": "d" * 32, "page": 0, "records": recs}
        return {
            **binding,
            "generation": "d" * 32,
            "complete": True,
            "collected_at": sync.now().isoformat(),
            "count": len(recs),
            "hashes": [hashlib.sha256(json.dumps(recs, sort_keys=True).encode()).hexdigest()] if recs else [],
        }

    cached_local = {
        "voucher_id": "vc-local",
        "entry_date": today_iso,
        "supplier": "Philixa GST TEST Supplier Local",
        "item": "Philixa GST TEST Goods18",
        "quantity": "4",
        "unit": "bags",
        "rate": "100",
        "amount": "400",
        "invoice_number": "LC-CACHE",
    }
    db = _ChatReadDB()
    # Two scalar queries: extra_actions (include_cache=False -> TallyAction once) + failed_fallback (Cache + Action)
    db.scalars_override = [
        _ScalarResult([]),
        _ScalarResult([SimpleNamespace(query={"supplier": "Philixa GST TEST Supplier Local"}, data={"records": [cached_local]}, collected_at=sync.now() - timedelta(minutes=5))]),
        _ScalarResult([]),
    ]
    monkeypatch.setattr(sync, "operation", partial_timeout_op)

    res = await supplier_purchase_read.read(db, _principal(), company.id, supplier=None)
    assert res["status"] == "completed"
    assert res["history_complete"] is False
    assert res["failed_suppliers"] == ["Philixa GST TEST Supplier Local"]
    assert res["history_count"] == 13
    assert len(res["history_records"]) == 13
    assert "Sharma Traders" in res["response"] and "Cement" in res["response"]
    assert "TimeNet" in res["response"] and "LED Monitor" in res["response"]
    assert "Philixa GST TEST Supplier Local" in res["response"] and "Philixa GST TEST Goods18" in res["response"]
    assert "Pehli 10/13 recent voucher lines dikhayi hain" in res["response"]


@pytest.mark.asyncio
async def test_all_supplier_read_runs_concurrently_without_concurrent_db_commits(
    monkeypatch: pytest.MonkeyPatch,
):
    """All-supplier live scan must serialize connector jobs cleanly (max_active == 1),
    commit DB at most once before gather, and still fail closed on _LiveEvidenceError tampering.
    """
    import asyncio

    company, _, catalog, els = _build_fixture_company_and_catalog()
    sharma, cement = els["Sharma Traders"], els["Cement"]
    today_iso = sync.now().astimezone(ZoneInfo("Asia/Kolkata")).date().isoformat()

    monkeypatch.setattr(drafts, "company_for", AsyncMock(return_value=company))
    monkeypatch.setattr(sync, "bound_device", AsyncMock(return_value=None))
    monkeypatch.setattr(
        sync,
        "saved_snapshot",
        AsyncMock(return_value=SimpleNamespace(collected_at=sync.now(), catalog=serialize_catalog(catalog))),
    )

    sharma_rec = _make_record(
        sharma, cement, voucher_id="vp-1", entry_date=today_iso, qty="5", unit="bags", rate="350", amount="1750", invoice_number="SH-P"
    )
    active = 0
    max_active = 0

    async def slow_serialized_op(db_arg, comp, kind, **kw):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        try:
            await asyncio.sleep(0.05)
            sup = kw["payload"]["supplier"]
            recs = [sharma_rec] if sup == "Sharma Traders" else []
            binding = {"company": comp.name, "identity": comp.identity, "query": digest_query(kw["payload"])}
            if "page" in kw:
                return {**binding, "generation": "9" * 32, "page": 0, "records": recs}
            return {
                **binding,
                "generation": "9" * 32,
                "complete": True,
                "collected_at": sync.now().isoformat(),
                "count": len(recs),
                "hashes": [hashlib.sha256(json.dumps(recs, sort_keys=True).encode()).hexdigest()] if recs else [],
            }
        finally:
            active -= 1

    db = _ChatReadDB()
    monkeypatch.setattr(sync, "operation", slow_serialized_op)
    res = await supplier_purchase_read.read(db, _principal(), company.id, supplier=None)
    assert res["status"] == "completed"
    assert res["history_complete"] is True
    assert res["total_amount"] == "1750"
    assert db.commits == 1
    assert max_active == 1, f"expected serialized connector jobs (max_active=1), got {max_active}"

    # Tampered evidence on one supplier must still fail closed rather than partial success
    async def tampered_op(db_arg, comp, kind, **kw):
        sup = kw["payload"]["supplier"]
        binding = {"company": comp.name, "identity": comp.identity, "query": digest_query(kw["payload"])}
        if sup == "TimeNet":
            return {**binding, "generation": "bad-gen", "complete": True, "collected_at": sync.now().isoformat(), "count": 0, "hashes": []}
        return {**binding, "generation": "9" * 32, "complete": True, "collected_at": sync.now().isoformat(), "count": 0, "hashes": []}

    monkeypatch.setattr(sync, "operation", tampered_op)
    tampered_res = await supplier_purchase_read.read(_ChatReadDB(), _principal(), company.id, supplier=None)
    assert tampered_res["data_source"] == "unavailable"
    assert tampered_res["history_complete"] is False


def test_resolve_time_period_all_kinds_leap_year_and_grounding():
    from datetime import date

    # Follow-up connector + server-side IST resolution (no hardcoded Hinglish phrase table)
    dates = intent_router.resolve_time_period(
        intent_router.TimePeriod(kind="previous_month", quote="Aur pichhle mahine?"),
        today=date(2026, 12, 3),
        message="Aur pichhle mahine?",
    )
    assert [(d.field, d.value) for d in dates] == [("from_date", "2026-11-01"), ("to_date", "2026-11-30")]

    # Leap-year vs non-leap February previous_month
    leap = intent_router.resolve_time_period(
        intent_router.TimePeriod(kind="previous_month", quote="last month"),
        today=date(2024, 3, 5),
        message="Show last month",
    )
    assert [(d.field, d.value) for d in leap] == [("from_date", "2024-02-01"), ("to_date", "2024-02-29")]
    non_leap = intent_router.resolve_time_period(
        intent_router.TimePeriod(kind="previous_month", quote="last month"),
        today=date(2026, 3, 5),
        message="Show last month",
    )
    assert [(d.field, d.value) for d in non_leap] == [("from_date", "2026-02-01"), ("to_date", "2026-02-28")]

    # All relative kinds
    ref = date(2026, 12, 14)  # Monday
    cases = [
        (intent_router.TimePeriod(kind="today", quote="aaj"), ("2026-12-14", "2026-12-14"), "aaj"),
        (intent_router.TimePeriod(kind="yesterday", quote="kal"), ("2026-12-13", "2026-12-13"), "kal"),
        (intent_router.TimePeriod(kind="this_week", quote="is hafte"), ("2026-12-14", "2026-12-14"), "is hafte"),
        (intent_router.TimePeriod(kind="last_week", quote="last week"), ("2026-12-07", "2026-12-13"), "last week"),
        (intent_router.TimePeriod(kind="current_month", quote="is mahine"), ("2026-12-01", "2026-12-14"), "is mahine"),
        (intent_router.TimePeriod(kind="last_n_days", days=30, quote="Pichhle 30 din"), ("2026-11-14", "2026-12-14"), "Pichhle 30 din"),
        (intent_router.TimePeriod(kind="current_year", quote="is saal"), ("2026-01-01", "2026-12-14"), "is saal"),
        (intent_router.TimePeriod(kind="previous_year", quote="last year"), ("2025-01-01", "2025-12-31"), "last year"),
        (intent_router.TimePeriod(kind="current_fy", quote="this FY"), ("2026-04-01", "2026-12-14"), "this FY"),
        (intent_router.TimePeriod(kind="previous_fy", quote="prev FY"), ("2025-04-01", "2026-03-31"), "prev FY"),
        (intent_router.TimePeriod(kind="named_month", month=10, year=2026, quote="October 2026"), ("2026-10-01", "2026-10-31"), "October 2026"),
        (
            intent_router.TimePeriod(kind="explicit_range", from_date="2026-10-01", to_date="2026-12-02", quote="01-10-2026 se 02-12-2026"),
            ("2026-10-01", "2026-12-02"),
            "01-10-2026 se 02-12-2026 tak TimeNet se kya liya?",
        ),
        (
            intent_router.TimePeriod(kind="explicit_range", from_date="01-10-2026", to_date="02-12-2026", quote="01-10-2026 se 02-12-2026"),
            ("2026-10-01", "2026-12-02"),
            "01-10-2026 se 02-12-2026 tak TimeNet se kya liya?",
        ),
    ]
    for tp, (exp_from, exp_to), msg in cases:
        resolved = intent_router.resolve_time_period(tp, today=ref, message=msg)
        assert [(d.field, d.value) for d in resolved] == [("from_date", exp_from), ("to_date", exp_to)]

    # Indian FY before April 1 belongs to prior year Apr 1
    pre_apr = intent_router.resolve_time_period(
        intent_router.TimePeriod(kind="current_fy", quote="this FY"),
        today=date(2026, 2, 15),
        message="this FY",
    )
    assert [(d.field, d.value) for d in pre_apr] == [("from_date", "2025-04-01"), ("to_date", "2026-02-15")]

    # Ungrounded explicit dates and ungrounded day counts must fail
    with pytest.raises(ValueError, match="Date evidence mismatch"):
        intent_router.resolve_time_period(
            intent_router.TimePeriod(kind="explicit_range", from_date="2020-01-01", to_date="2020-01-31", quote="Pichhle 30 din"),
            today=ref,
            message="Pichhle 30 din",
        )
    with pytest.raises(ValueError, match="Date evidence mismatch"):
        intent_router.resolve_time_period(
            intent_router.TimePeriod(kind="last_n_days", days=90, quote="Pichhle 30 din"),
            today=ref,
            message="Pichhle 30 din",
        )


@pytest.mark.asyncio
async def test_ambiguous_item_clarifies_early_even_when_stale_capture_times_out(
    monkeypatch: pytest.MonkeyPatch,
):
    company, _, catalog, _ = _build_fixture_company_and_catalog()
    stale = SimpleNamespace(collected_at=sync.now() - timedelta(hours=3), catalog=serialize_catalog(catalog))
    monkeypatch.setattr(drafts, "company_for", AsyncMock(return_value=company))
    monkeypatch.setattr(sync, "saved_snapshot", AsyncMock(return_value=stale))
    capture_spy = AsyncMock(side_effect=TimeoutError("snapshot timeout"))
    op_spy = AsyncMock(side_effect=AssertionError("Ambiguous item must clarify before voucher scans"))
    monkeypatch.setattr(sync, "capture_snapshot", capture_spy)
    monkeypatch.setattr(sync, "operation", op_spy)

    res = await supplier_purchase_read.read(_ChatReadDB(), _principal(), company.id, item_name="Goods")
    assert res["needs_clarification"] is True
    assert {c["name"] for c in res["tally_choices"]} == {"Philixa GST TEST Goods18", "Philixa GST TEST Goods5"}
    assert capture_spy.await_count == 0
    assert op_spy.await_count == 0


@pytest.mark.asyncio
async def test_classify_accepts_last_read_followup_date_with_prior_supplier_quote(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(intent_router_model, "ready", lambda: True)
    monkeypatch.setattr(
        "app.ai.engine_manager.get_active_engine",
        AsyncMock(return_value="groq"),
    )
    monkeypatch.setattr(intent_router_model.groq_gateway, "enabled", lambda: True)
    monkeypatch.setattr(
        intent_router_model,
        "get_settings",
        lambda: SimpleNamespace(
            ai_api_key="test-key",
            groq_api_key="",
            gemini_api_key="",
            ai_model="llama-3.1-8b-instant",
            ai_economy_model="openai/gpt-oss-20b",
        ),
    )
    monkeypatch.setattr(
        intent_router_model,
        "GroqProvider",
        lambda s: SimpleNamespace(base_url="https://api.groq.com/openai/v1/chat/completions"),
    )

    wire_payload = {
        "intent": "supplier_query",
        "party_name": "TimeNet",
        "supplier_question": {"data": "purchases", "quote": "kya liya"},
        "time_period": {"kind": "previous_month", "quote": "Aur pichhle mahine?"},
        "context_relation": "standalone",
    }
    monkeypatch.setattr(
        intent_router_model,
        "_post_json",
        lambda url, body, headers, **kw: {
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(wire_payload)}}],
            "usage": {"total_tokens": 50},
        },
    )
    ctx = {
        "today_date": "2026-12-03",
        "last_read": {
            "intent": "purchase_history_read",
            "company_id": COMPANY_ID,
            "party_name": "TimeNet",
            "item_name": None,
        },
    }
    decision, _ = await intent_router_model.classify("Aur pichhle mahine?", ctx, "route-followup-1")
    assert decision.intent == "purchase_history_read"
    assert decision.party_name == "TimeNet"
    assert [(d.field, d.value) for d in decision.report_dates] == [
        ("from_date", "2026-11-01"),
        ("to_date", "2026-11-30"),
    ]


@pytest.mark.asyncio
async def test_unverified_supplier_param_never_uses_regex_reclassification(
    monkeypatch: pytest.MonkeyPatch,
):
    company, _, catalog, _ = _build_fixture_company_and_catalog()

    monkeypatch.setattr(drafts, "company_for", AsyncMock(return_value=company))
    monkeypatch.setattr(sync, "bound_device", AsyncMock(return_value=None))
    monkeypatch.setattr(sync, "saved_snapshot", AsyncMock(return_value=SimpleNamespace(collected_at=sync.now(), catalog=serialize_catalog(catalog))))

    op_spy = AsyncMock(side_effect=AssertionError("Unverified supplier must not fall back to a full voucher scan"))
    monkeypatch.setattr(sync, "operation", op_spy)

    for bad_supplier in ("XYZ Traders", "Goods", "Cement", "Pichhle 30 din me kya purchase hua?"):
        res = await supplier_purchase_read.read(_ChatReadDB(), _principal(), company.id, supplier=bad_supplier)
        assert res["history_count"] == 0
        assert res["history_records"] == []
        assert f"'{bad_supplier}' naam ka verified supplier Tally masters mein nahi mila." in res["response"]
        assert op_spy.await_count == 0


def test_resolve_defaults_missing_supplier_question_on_last_read_followup():
    wire = intent_router_model.WireRoute(
        intent="supplier_query",
        party_name="TimeNet",
        supplier_question=None,
        time_period=intent_router.TimePeriod(kind="previous_month", quote="Aur pichhle mahine?"),
        context_relation="standalone",
    )
    ctx = {
        "today_date": "2026-12-03",
        "last_read": {"intent": "purchase_history_read", "company_id": COMPANY_ID, "party_name": "TimeNet"},
    }
    decision = intent_router_model.resolve(wire, ctx, "Aur pichhle mahine?")
    assert decision.intent == "purchase_history_read"
    assert decision.party_name == "TimeNet"
    assert [(d.field, d.value) for d in decision.report_dates] == [
        ("from_date", "2026-11-01"),
        ("to_date", "2026-11-30"),
    ]


def test_validate_evidence_accepts_close_typos_and_rejects_hallucinations():
    base_item = intent_router.RouteDecision(
        intent="purchase_history_read",
        relation="standalone",
        handler="domain_read",
        item_name="Cement",
        reason="semantic_purchase_history_read",
    )
    validated_item = intent_router.validate_evidence(base_item, "Cemnt kis se kharidte hain?", {})
    assert validated_item.item_name == "Cement"

    base_sup = intent_router.RouteDecision(
        intent="purchase_history_read",
        relation="standalone",
        handler="domain_read",
        party_name="Sharma Traders",
        reason="semantic_purchase_history_read",
    )
    validated_sup = intent_router.validate_evidence(base_sup, "Sarma Traders se kya kharida?", {})
    assert validated_sup.party_name == "Sharma Traders"

    hallucinated = base_item.model_copy(update={"item_name": "TimeNet"})
    with pytest.raises(ValueError, match="Item query lacks message evidence"):
        intent_router.validate_evidence(hallucinated, "Cement kis se kharida?", {})

    short_bogus = base_item.model_copy(update={"item_name": "AB"})
    with pytest.raises(ValueError, match="Item query lacks message evidence"):
        intent_router.validate_evidence(short_bogus, "Cement kis se kharida?", {})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_code",
    ["provider_output_incomplete", "provider_output_invalid", "provider_transport_unavailable"],
)
async def test_gemini_status_none_output_or_transport_errors_failover_to_groq(
    monkeypatch: pytest.MonkeyPatch,
    error_code: str,
):
    from app.ai.engine_manager import EngineRequestError

    monkeypatch.setenv("PHILIXA_CROSS_PROVIDER_FAILOVER", "1")
    monkeypatch.setattr(intent_router_model, "ready", lambda: True)
    monkeypatch.setattr(
        "app.ai.engine_manager.get_active_engine",
        AsyncMock(return_value="gemini"),
    )
    monkeypatch.setattr(intent_router_model.groq_gateway, "enabled", lambda: True)
    monkeypatch.setattr(
        intent_router_model,
        "get_settings",
        lambda: SimpleNamespace(
            ai_api_key="test-key",
            groq_api_key="",
            gemini_api_key="gem-key",
            ai_model="llama-3.1-8b-instant",
            ai_economy_model="openai/gpt-oss-20b",
        ),
    )
    monkeypatch.setattr(
        intent_router_model,
        "GroqProvider",
        lambda s: SimpleNamespace(base_url="https://api.groq.com/openai/v1/chat/completions"),
    )
    monkeypatch.setattr(
        "app.ai.engine_manager.call_gemini_json",
        AsyncMock(side_effect=EngineRequestError(error_code)),
    )
    wire_payload = {
        "intent": "supplier_query",
        "party_name": None,
        "item_name": None,
        "supplier_question": {"data": "purchases", "quote": "Pichhle 30 din me kya purchase hua?"},
        "time_period": {"kind": "last_n_days", "days": 30, "quote": "Pichhle 30 din"},
        "context_relation": "standalone",
    }
    monkeypatch.setattr(
        intent_router_model,
        "_post_json",
        lambda url, body, headers, **kw: {
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(wire_payload)}}],
            "usage": {"total_tokens": 60},
        },
    )

    decision, usage = await intent_router_model.classify(
        "Pichhle 30 din me kya purchase hua?",
        {"today_date": "2026-12-06"},
        "route-failover-1",
    )
    assert decision.intent == "purchase_history_read"
    assert usage["provider"] == "groq"
    assert usage["failover_from"] == "gemini"


@pytest.mark.asyncio
async def test_redis_purchase_history_cache_isolation_and_write_invalidation(
    monkeypatch: pytest.MonkeyPatch,
):
    from app.services.tally import tally_purchase_history as tph

    store: dict[str, bytes] = {}
    ttls: dict[str, int] = {}

    class _FakeRedis:
        async def get(self, key: str):
            return store.get(key)

        async def set(self, key: str, value: str, ex: int | None = None):
            store[key] = value.encode("utf-8")
            if ex is not None:
                ttls[key] = ex

        async def incr(self, key: str):
            cur = int((store.get(key) or b"0").decode("utf-8")) + 1
            store[key] = str(cur).encode("utf-8")
            return cur

        async def expire(self, key: str, ttl: int):
            ttls[key] = ttl

        async def aclose(self):
            return None

    monkeypatch.setattr("app.core.redis.get_redis_client", AsyncMock(side_effect=lambda: _FakeRedis()))
    collected = datetime.now(timezone.utc)
    recs = [{"voucher_id": "v1", "item": "Cement", "quantity": "25", "rate": "350", "amount": "8750"}]

    await tph.write_cached_history(
        "org-1", "comp-1", "cred-hash-1", "qdig-1", recs, collected, ["Discounted historical line needs review."]
    )
    hit = await tph.read_cached_history("org-1", "comp-1", "cred-hash-1", "qdig-1")
    assert hit is not None
    cached_recs, cached_ts, cached_issues = hit
    assert cached_recs == recs
    assert cached_ts == collected
    assert cached_issues == ["Discounted historical line needs review."]

    # Strict tenant/company/credential isolation
    assert await tph.read_cached_history("org-2", "comp-1", "cred-hash-1", "qdig-1") is None
    assert await tph.read_cached_history("org-1", "comp-2", "cred-hash-1", "qdig-1") is None
    assert await tph.read_cached_history("org-1", "comp-1", "cred-hash-2", "qdig-1") is None

    # O(1) version invalidation immediately hides stale entry for comp-1
    await tph.invalidate_history_cache("org-1", "comp-1")
    assert await tph.read_cached_history("org-1", "comp-1", "cred-hash-1", "qdig-1") is None


def test_purchase_ranking_wire_contract_and_decimal_unit_separation():
    wire = intent_router_model.WireRoute(
        intent="supplier_query",
        supplier_question=intent_router_model.SupplierQuestion(
            data="purchases",
            ranking="top_spend",
            quote="sabse jada stock kharida",
        ),
        context_relation="standalone",
    )
    decision = intent_router_model.resolve(wire, {}, "SABSE JADA HAMNE KONSA STOCK KHARIDA")
    assert decision.intent == "purchase_history_read"
    assert decision.ranking == "top_spend"
    assert decision.item_name is None

    # Invalid ranking on stock_read must fail closed
    with pytest.raises(ValueError, match="Unexpected ranking"):
        intent_router.RouteDecision(
            intent="stock_read",
            relation="standalone",
            handler="domain_read",
            item_name="*",
            ranking="top_spend",
            reason="invalid",
        )

    records = [
        {"supplier": "TimeNet", "item": "Processor i3", "quantity": "12", "unit": "Nos", "rate": "9950", "amount": "119400"},
        {"supplier": "TimeNet", "item": "LED Monitor", "quantity": "12", "unit": "Nos", "rate": "7600", "amount": "91200"},
        {"supplier": "Sharma Traders", "item": "Cement", "quantity": "25", "unit": "bags", "rate": "350", "amount": "8750"},
    ]
    ranked_spend = supplier_purchase_read._compute_purchase_rankings(records, "top_spend")
    assert ranked_spend is not None
    assert ranked_spend["top_by_spend"][0]["item"] == "Processor i3"
    assert ranked_spend["top_by_spend"][0]["amount"] == "119400"
    assert "₹1,19,400" in ranked_spend["headline"]
    # Units stay strictly separated (bags vs Nos are never summed together)
    assert set(ranked_spend["top_by_qty_by_unit"]) == {"Nos", "bags"}
    assert ranked_spend["top_by_qty_by_unit"]["bags"][0]["item"] == "Cement"
    assert ranked_spend["top_by_qty_by_unit"]["bags"][0]["quantity"] == "25"
    assert "+1 aur, 12 Nos each" in ranked_spend["headline"]

    ranked_sup = supplier_purchase_read._compute_purchase_rankings(records, "top_supplier")
    assert ranked_sup["top_suppliers"][0]["supplier"] == "TimeNet"
    assert ranked_sup["top_suppliers"][0]["amount"] == "210600"
    assert "₹2,10,600" in ranked_sup["headline"]


@pytest.mark.asyncio
async def test_purchase_ranking_end_to_end_live_read(monkeypatch: pytest.MonkeyPatch):
    company, _, catalog, els = _build_fixture_company_and_catalog()
    sharma, timenet = els["Sharma Traders"], els["TimeNet"]
    cement, monitor = els["Cement"], els["LED Monitor"]
    today_iso = sync.now().astimezone(ZoneInfo("Asia/Kolkata")).date().isoformat()
    recs_map = {
        "Sharma Traders": [_make_record(sharma, cement, voucher_id="v1", entry_date=today_iso, qty="25", unit="bags", rate="350", amount="8750", invoice_number="SH-1")],
        "TimeNet": [_make_record(timenet, monitor, voucher_id="v2", entry_date=today_iso, qty="12", unit="Nos", rate="7600", amount="91200", invoice_number="TN-1")],
        "Philixa GST TEST Supplier Local": [],
        "Philixa GST TEST Supplier Interstate": [],
    }

    async def fake_op(db_arg, comp, kind, **kw):
        sup = kw["payload"]["supplier"]
        recs = recs_map[sup]
        binding = {"company": comp.name, "identity": comp.identity, "query": digest_query(kw["payload"])}
        if "page" in kw:
            return {**binding, "generation": "c" * 32, "page": 0, "records": recs}
        return {
            **binding,
            "generation": "c" * 32,
            "complete": True,
            "collected_at": sync.now().isoformat(),
            "count": len(recs),
            "hashes": [hashlib.sha256(json.dumps(recs, sort_keys=True).encode()).hexdigest()] if recs else [],
        }

    def wire_fn(msg, ctx):
        return {
            "intent": "supplier_query",
            "supplier_question": {"data": "purchases", "ranking": "top_spend", "quote": msg},
            "context_relation": "standalone",
        }

    _patch_common_router(monkeypatch, company, catalog, wire_fn=wire_fn)
    monkeypatch.setattr(sync, "operation", fake_op)
    db = _ChatReadDB()
    res = await routes_business.command(
        CommandRequest(text="SABSE JADA HAMNE KONSA STOCK KHARIDA", request_id=secrets.token_hex(16)),
        _principal(),
        db,
    )
    assert res["response_kind"] == "purchase_history"
    assert res["ranking"] == "top_spend"
    assert res["ranking_summary"]["top_by_spend"][0]["item"] == "LED Monitor"
    assert "₹91,200" in res["ranking_summary"]["headline"]
    assert res["history_summary"][0]["item"] == "LED Monitor"




