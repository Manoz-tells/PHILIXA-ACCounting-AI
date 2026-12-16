"""TDD regression suite for semantic routing, master_creation, restrictions, and runtime enforcement.

Runs fully offline with mocked DB/classifier/tools; no live model, DB, or Tally calls.
"""
from __future__ import annotations

import asyncio
import copy
import json
import secrets
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, ValidationError

from app.ai.groq_gateway import QuotaDeferred
from app.models.agent_task import AgentTask
from app.models.business_route import BusinessRoute
from app.services.routing import business_command_service, business_router, intent_router, intent_router_model
from app.services.agent import task_agent_model, task_agent_runtime, task_agent_service
from app.ai.engine_manager import EngineRequestError
from app.services.routing.business_command_service import CommandRequest
from app.services.routing.intent_router import RouteDecision, fast_route, first_step, validate_evidence
from app.services.routing.intent_router_model import RoutingOutputError, WireRoute, resolve
from app.services.agent.task_agent_runtime import Tool, ToolResult


TASK_ID = "a" * 32
DRAFT_ID = "b" * 32
COMPANY_ID = "c" * 32
DOC_ID = "d" * 32
CONV_ID = "e" * 32

ACTIVE_CHAT_CTX = {
    "task_id": TASK_ID,
    "draft_id": DRAFT_ID,
    "can_continue": True,
    "focused": True,
    "choices": [],
    "attachment_index": [],
}

ACTIVE_ATTACHED_CTX = {
    **ACTIVE_CHAT_CTX,
    "attachment_document_ids": [DOC_ID],
    "attachment_index": [{"document_id": DOC_ID, "drafts": [{"id": DRAFT_ID, "revision": 0}]}],
}


class _EmptyArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _DraftIdArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    draft_id: str


class _CreateMastersArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    draft_id: str
    create_supplier: bool = True
    create_items: bool = True
    unit_definitions: list[dict] = []


class _BillFieldsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    draft_id: str
    fields: list[str]


class _FakeRouteDB:
    """In-memory async DB double supporting BusinessRoute queries and commit/rollback."""

    def __init__(self) -> None:
        self.routes: dict[str, BusinessRoute] = {}
        self.commits = 0
        self.rollbacks = 0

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

    async def scalar(self, stmt):
        desc = stmt.column_descriptions[0]
        entity = desc["entity"]
        if entity is not BusinessRoute:
            return None
        rows = [copy.copy(r) for r in self.routes.values() if self._matches(r, stmt)]
        rows.sort(key=lambda r: r.created_at, reverse=True)
        if not rows:
            return None
        row = self.routes[rows[0].id]
        expr = desc["expr"]
        if expr is BusinessRoute:
            return row
        return getattr(row, expr.key)

    async def execute(self, stmt):
        table = getattr(stmt, "table", None)
        if table is not None and table.name == BusinessRoute.__tablename__:
            params = stmt.compile().params
            key = (params["organization_id"], params["user_id"], params["request_id"])
            conflict = any(
                (r.organization_id, r.user_id, r.request_id) == key for r in self.routes.values()
            )
            if not conflict:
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

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1


def _principal(org_id: str = "org-1", user_id: str = "user-1", role: str = "admin") -> SimpleNamespace:
    return SimpleNamespace(
        organization_id=org_id,
        user_id=user_id,
        role=role,
        session_id="sess-1",
    )


def _wire_response(wire_dict: dict) -> dict:
    return {
        "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(wire_dict)}}],
        "usage": {"total_tokens": 64},
    }


def _patch_classifier_transport(monkeypatch: pytest.MonkeyPatch, payload_or_list):
    """Patch Groq transport only; keep real WireRoute/resolve/validate_evidence active."""
    settings = SimpleNamespace(
        ai_api_key="synthetic-key",
        groq_api_key=None,
        gemini_api_key="",
        ai_economy_model="openai/gpt-oss-20b",
    )
    responses = list(payload_or_list) if isinstance(payload_or_list, list) else [payload_or_list]
    calls = []

    def _fake_post(url, body, headers, timeout_seconds=7, max_attempts=1):
        calls.append((url, body))
        return _wire_response(responses.pop(0))

    monkeypatch.setattr(intent_router_model, "ready", lambda: True)
    monkeypatch.setattr(intent_router_model, "get_settings", lambda: settings)
    monkeypatch.setattr(
        intent_router_model,
        "GroqProvider",
        lambda _s: SimpleNamespace(base_url="https://api.groq.com/openai/v1/chat/completions"),
    )
    monkeypatch.setattr(intent_router_model.groq_gateway, "enabled", lambda: True)
    monkeypatch.setattr(intent_router_model, "_post_json", _fake_post)
    return calls


# ---------------------------------------------------------------------------
# 1. fast_route() free-form / counterexample / ambiguity invariants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "message",
    [
        "Can you create a supplier in Tally?",
        "Explain how to create a supplier in Tally",
        "Do not create any supplier or item; just show the current bill",
        "Please create the missing supplier in Tally",
        "Kya aap Tally me supplier bana sakte ho?",
        "Supplier kaise create karte hain?",
        "Tally me bill entry kaise karte hain?",
        "Create a ledger?",
        "Do not enter this bill in Tally",
        "Supplier mat banao",
        'He said "create supplier"',
        "Do not create a stock item",
    ],
)
def test_fast_route_returns_none_for_free_form_master_and_bill_text(message: str):
    for ctx in (ACTIVE_CHAT_CTX, ACTIVE_ATTACHED_CTX, {}):
        route = fast_route(message, ctx)
        assert route is None, f"fast_route unexpectedly matched {message!r} with {route}"


@pytest.mark.parametrize(
    "message",
    [
        "5 bags cement kharide Sharma Traders se per bag 350rs ka",
        "Sharma Traders se kya kharida hai?",
    ],
)
def test_fast_route_returns_none_for_purchase_and_supplier_history(message: str):
    for ctx in ({}, ACTIVE_CHAT_CTX):
        assert fast_route(message, ctx) is None


@pytest.mark.parametrize("message", ["haan", "iska", "done", "हाँ", "जी"])
def test_fast_route_ambiguous_acknowledgements_route_to_clarify_only(message: str):
    decision = fast_route(message, ACTIVE_CHAT_CTX)
    assert decision is not None
    assert decision.intent == "clarification"
    assert decision.handler == "clarify"
    assert decision.target_task_id is None
    assert decision.target_draft_id is None
    assert not decision.explicit_fields


def test_fast_route_preserves_legitimate_typed_controls_greetings_and_defers_stock():
    sel = fast_route("anything", ACTIVE_CHAT_CTX, selection=True)
    assert sel is not None and sel.handler == "domain_continuation" and sel.reason == "typed_control"
    ref = fast_route("anything", ACTIVE_CHAT_CTX, refresh=True)
    assert ref is not None and ref.handler == "domain_continuation" and ref.reason == "typed_control"
    hi = fast_route("hi", ACTIVE_CHAT_CTX)
    assert hi is not None and hi.handler == "direct_reply" and hi.intent == "greeting"
    assert fast_route("stock kitna hai", ACTIVE_CHAT_CTX) is None


# ---------------------------------------------------------------------------
# 2. WireRoute / RouteDecision schema, restrictions, resolve() & first_step()
# ---------------------------------------------------------------------------


def test_intent_router_version_and_master_creation_schema_contract():
    assert intent_router.VERSION == "intent-router-v3.9"

    ok_continue = RouteDecision(
        intent="master_creation",
        relation="continue_current",
        handler="domain_continuation",
        target_task_id=TASK_ID,
        target_draft_id=DRAFT_ID,
        master_targets=["supplier"],
        restrictions=[],
        reason="semantic_master_creation",
    )
    assert ok_continue.master_targets == ["supplier"]

    ok_clarify = RouteDecision(
        intent="master_creation",
        relation="unclear",
        handler="clarify",
        reason="clarify_master",
    )
    assert ok_clarify.handler == "clarify"

    for bad_handler, bad_relation in (
        ("agent", "standalone"),
        ("direct_reply", "standalone"),
        ("domain_read", "standalone"),
        ("domain_document", "standalone"),
    ):
        with pytest.raises(ValidationError):
            RouteDecision(
                intent="master_creation",
                relation=bad_relation,
                handler=bad_handler,
                document_fields=["party_name"] if bad_handler == "domain_document" else [],
                conversational_reply="ok" if bad_handler == "direct_reply" else None,
                reason="invalid_handler",
            )

    with pytest.raises(ValidationError):
        RouteDecision(
            intent="help",
            relation="standalone",
            handler="direct_reply",
            conversational_reply="Can help.",
            master_targets=["supplier"],
            reason="bad_targets",
        )

    with pytest.raises(ValidationError):
        RouteDecision(
            intent="master_creation",
            relation="continue_current",
            handler="domain_continuation",
            target_task_id=TASK_ID,
            target_draft_id=DRAFT_ID,
            master_targets=["ledger"],
            reason="bad_target_literal",
        )


def test_route_decision_restrictions_invariants():
    with pytest.raises(ValidationError):
        RouteDecision(
            intent="master_creation",
            relation="continue_current",
            handler="domain_continuation",
            target_task_id=TASK_ID,
            target_draft_id=DRAFT_ID,
            restrictions=["no_master_creation"],
            reason="conflict",
        )

    mutating_cases = [
        ("purchase", "standalone", "agent", None, None),
        ("bill_processing", "continue_current", "domain_continuation", TASK_ID, DRAFT_ID),
        ("master_creation", "continue_current", "domain_continuation", TASK_ID, DRAFT_ID),
        ("correction", "continue_current", "domain_continuation", TASK_ID, None),
    ]
    for intent, relation, handler, tid, did in mutating_cases:
        with pytest.raises(ValidationError):
            RouteDecision(
                intent=intent,
                relation=relation,
                handler=handler,
                target_task_id=tid,
                target_draft_id=did,
                restrictions=["no_draft_mutation"],
                reason="conflict",
            )

    doc_ok = RouteDecision(
        intent="document_question",
        relation="switch_topic",
        handler="domain_document",
        target_draft_id=DRAFT_ID,
        document_fields=["party_name", "invoice_total"],
        restrictions=["no_master_creation", "no_draft_mutation"],
        reason="semantic_document_question",
    )
    assert doc_ok.restrictions == ["no_master_creation", "no_draft_mutation"]

    purchase_no_post = RouteDecision(
        intent="purchase",
        relation="standalone",
        handler="agent",
        restrictions=["no_posting"],
        reason="semantic_purchase",
    )
    assert purchase_no_post.restrictions == ["no_posting"]


def test_wire_route_and_routing_schema_support_master_creation_and_restrictions():
    schema = intent_router_model.routing_schema()
    assert "master_creation" in schema["properties"]["intent"]["enum"]
    assert "master_targets" in schema["properties"]
    assert "restrictions" in schema["properties"]
    assert "master_targets" in schema["required"]
    assert "restrictions" in schema["required"]
    assert schema["additionalProperties"] is False

    wire = WireRoute(
        intent="master_creation",
        context_relation="continue_current",
        document_draft_id=DRAFT_ID,
        master_targets=["supplier", "items"],
        restrictions=["no_posting"],
    )
    assert wire.master_targets == ["supplier", "items"]
    assert wire.restrictions == ["no_posting"]


def test_resolve_master_creation_requires_continuable_target_or_clarifies():
    for bad_ctx in (
        {},
        {"task_id": TASK_ID, "can_continue": True},
        {"task_id": TASK_ID, "draft_id": DRAFT_ID, "can_continue": False},
        {"draft_id": DRAFT_ID, "can_continue": True},
    ):
        wire = WireRoute(
            intent="master_creation",
            context_relation="continue_current",
            master_targets=["supplier"],
        )
        resolved = resolve(wire, bad_ctx, "Please create the missing supplier in Tally")
        assert resolved.intent == "clarification"
        assert resolved.handler == "clarify"
        assert resolved.reason == "master_creation_target_unclear"
        assert resolved.target_task_id is None
        assert resolved.target_draft_id is None

    foreign_wire = WireRoute(
        intent="master_creation",
        context_relation="continue_current",
        document_draft_id="f" * 32,
        master_targets=["supplier"],
    )
    foreign_resolved = resolve(foreign_wire, ACTIVE_CHAT_CTX, "Create supplier")
    assert foreign_resolved.handler == "clarify"
    assert foreign_resolved.reason == "master_creation_target_unclear"

    ok_wire = WireRoute(
        intent="master_creation",
        context_relation="continue_current",
        master_targets=["supplier", "supplier"],
        restrictions=["no_posting", "no_posting"],
    )
    ok_resolved = resolve(ok_wire, ACTIVE_CHAT_CTX, "Create supplier")
    assert ok_resolved.intent == "master_creation"
    assert ok_resolved.handler == "domain_continuation"
    assert ok_resolved.target_task_id == TASK_ID
    assert ok_resolved.target_draft_id == DRAFT_ID
    assert ok_resolved.master_targets == ["supplier"]
    assert ok_resolved.restrictions == ["no_posting"]

    stripped = resolve(
        WireRoute(intent="help", conversational_reply="Help text", master_targets=["items"]),
        ACTIVE_CHAT_CTX,
        "How to create item?",
    )
    assert stripped.master_targets == []

    corr_msg = "Invoice number INV-889 aur rate 410 kar do"
    corr_stripped = resolve(
        WireRoute(
            intent="correction",
            context_relation="continue_current",
            document_draft_id=DRAFT_ID,
            explicit_fields=[
                {"path": "invoice_number", "value": "INV-889", "quote": "INV-889"},
                {"path": "lines.0.rate", "value": "410", "quote": "410"},
            ],
        ),
        ACTIVE_CHAT_CTX,
        corr_msg,
    )
    assert corr_stripped.intent == "correction"
    assert corr_stripped.handler == "domain_continuation"
    assert corr_stripped.target_task_id == TASK_ID
    assert corr_stripped.target_draft_id is None
    assert [(m.path, m.value) for m in corr_stripped.explicit_fields] == [
        ("invoice_number", "INV-889"),
        ("lines.0.rate", "410"),
    ]
    validate_evidence(corr_stripped, corr_msg, ACTIVE_CHAT_CTX)

    with pytest.raises(ValueError):
        resolve(
            WireRoute(
                intent="master_creation",
                context_relation="continue_current",
                restrictions=["no_master_creation"],
            ),
            ACTIVE_CHAT_CTX,
            "Create supplier",
        )

    for mut_intent, rel in (
        ("purchase", "standalone"),
        ("bill_processing", "continue_current"),
        ("correction", "continue_current"),
    ):
        with pytest.raises(ValueError):
            resolve(
                WireRoute(
                    intent=mut_intent,
                    context_relation=rel,
                    restrictions=["no_draft_mutation"],
                ),
                ACTIVE_CHAT_CTX,
                "Do not change draft",
            )


def test_first_step_for_master_creation_and_no_master_creation_guard():
    sup_only = RouteDecision(
        intent="master_creation",
        relation="continue_current",
        handler="domain_continuation",
        target_task_id=TASK_ID,
        target_draft_id=DRAFT_ID,
        master_targets=["supplier"],
        reason="semantic_master_creation",
    )
    step = first_step(sup_only, ACTIVE_CHAT_CTX)
    assert step is not None
    assert step["tool"] == "create_tally_masters"
    assert step["arguments"] == {
        "draft_id": DRAFT_ID,
        "create_supplier": True,
        "create_items": False,
    }

    items_only = sup_only.model_copy(update={"master_targets": ["items"]})
    assert first_step(items_only, ACTIVE_CHAT_CTX)["arguments"] == {
        "draft_id": DRAFT_ID,
        "create_supplier": False,
        "create_items": True,
    }

    both_default = sup_only.model_copy(update={"master_targets": []})
    assert first_step(both_default, ACTIVE_CHAT_CTX)["arguments"] == {
        "draft_id": DRAFT_ID,
        "create_supplier": True,
        "create_items": True,
    }

    bypass = RouteDecision.model_construct(
        intent="master_creation",
        relation="continue_current",
        handler="domain_continuation",
        target_task_id=TASK_ID,
        target_draft_id=DRAFT_ID,
        master_targets=["supplier"],
        restrictions=["no_master_creation"],
        reason="bypass",
    )
    assert first_step(bypass, ACTIVE_CHAT_CTX) is None


def test_intent_router_model_classify_scenarios(monkeypatch: pytest.MonkeyPatch):
    async def _run():
        # 1. Capability question -> help
        _patch_classifier_transport(
            monkeypatch,
            WireRoute(
                intent="help",
                context_relation="switch_topic",
                conversational_reply="Haan, approval ke baad missing Tally masters prepare kar sakti hoon.",
            ).model_dump(),
        )
        cap_dec, _ = await intent_router_model.classify(
            "Can you create a supplier in Tally?", ACTIVE_CHAT_CTX, "1" * 32
        )
        assert cap_dec.intent == "help"
        assert cap_dec.handler == "direct_reply"
        assert cap_dec.target_task_id is None
        assert cap_dec.target_draft_id is None

        # 2. How-to explanation -> help
        _patch_classifier_transport(
            monkeypatch,
            WireRoute(
                intent="help",
                context_relation="switch_topic",
                conversational_reply="Tally me supplier create karne ke liye Gateway -> Create -> Ledger use karein.",
            ).model_dump(),
        )
        how_dec, _ = await intent_router_model.classify(
            "Explain how to create a supplier in Tally", ACTIVE_CHAT_CTX, "2" * 32
        )
        assert how_dec.intent == "help"
        assert how_dec.handler == "direct_reply"

        # 3. Explicit master command -> master_creation + first_step -> create_tally_masters
        _patch_classifier_transport(
            monkeypatch,
            WireRoute(
                intent="master_creation",
                context_relation="continue_current",
                document_draft_id=DRAFT_ID,
                master_targets=["supplier"],
            ).model_dump(),
        )
        cmd_dec, _ = await intent_router_model.classify(
            "Please create the missing supplier in Tally", ACTIVE_CHAT_CTX, "3" * 32
        )
        assert cmd_dec.intent == "master_creation"
        assert cmd_dec.handler == "domain_continuation"
        assert cmd_dec.target_task_id == TASK_ID
        assert cmd_dec.target_draft_id == DRAFT_ID
        assert first_step(cmd_dec, ACTIVE_CHAT_CTX)["tool"] == "create_tally_masters"

        # 4. Negation + read -> document_question with restrictions=['no_master_creation']
        _patch_classifier_transport(
            monkeypatch,
            WireRoute(
                intent="document_question",
                context_relation="continue_current",
                document_draft_id=DRAFT_ID,
                document_fields=["party_name", "lines", "invoice_total"],
                restrictions=["no_master_creation"],
            ).model_dump(),
        )
        neg_dec, _ = await intent_router_model.classify(
            "Do not create any supplier or item; just show the current bill",
            ACTIVE_CHAT_CTX,
            "4" * 32,
        )
        assert neg_dec.intent == "document_question"
        assert neg_dec.handler == "domain_document"
        assert neg_dec.restrictions == ["no_master_creation"]
        assert neg_dec.target_draft_id == DRAFT_ID
        assert neg_dec.target_task_id is None

        # 5. Topic switch during active purchase task (stock_read)
        _patch_classifier_transport(
            monkeypatch,
            WireRoute(
                intent="stock_read",
                context_relation="switch_topic",
                item_name="Cement",
            ).model_dump(),
        )
        stock_dec, _ = await intent_router_model.classify(
            "Cement ka stock check karo", ACTIVE_CHAT_CTX, "5" * 32
        )
        assert stock_dec.intent == "stock_read"
        assert stock_dec.relation == "switch_topic"
        assert stock_dec.target_task_id is None

        # 6. Mixed request -> compound
        _patch_classifier_transport(
            monkeypatch,
            WireRoute(
                intent="compound",
                context_relation="switch_topic",
                restrictions=["no_master_creation"],
            ).model_dump(),
        )
        comp_dec, _ = await intent_router_model.classify(
            "Stock dikhao aur ek naya Cement purchase add karo, master mat banana",
            ACTIVE_CHAT_CTX,
            "6" * 32,
        )
        assert comp_dec.intent == "compound"
        assert comp_dec.handler == "agent"
        assert comp_dec.restrictions == ["no_master_creation"]

        # 7. Correction preserving explicit quantity/rate
        msg = "Rate 340 kar do, quantity 5 hi rakho"
        _patch_classifier_transport(
            monkeypatch,
            WireRoute(
                intent="correction",
                context_relation="continue_current",
                explicit_fields=[
                    {"path": "lines.0.rate", "value": "340", "quote": "340"},
                    {"path": "lines.0.quantity", "value": "5", "quote": "5"},
                ],
            ).model_dump(),
        )
        corr_dec, _ = await intent_router_model.classify(msg, ACTIVE_CHAT_CTX, "7" * 32)
        assert corr_dec.intent == "correction"
        assert corr_dec.handler == "domain_continuation"
        assert [(m.path, m.value) for m in corr_dec.explicit_fields] == [
            ("lines.0.rate", "340"),
            ("lines.0.quantity", "5"),
        ]

        # 8. Contradictory wire output raises RoutingOutputError
        _patch_classifier_transport(
            monkeypatch,
            WireRoute(
                intent="master_creation",
                context_relation="continue_current",
                restrictions=["no_master_creation"],
            ).model_dump(),
        )
        with pytest.raises(RoutingOutputError):
            await intent_router_model.classify("Create supplier", ACTIVE_CHAT_CTX, "8" * 32)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. business_router.py integration tests (mocked DB / classifier)
# ---------------------------------------------------------------------------


def _setup_router_env(monkeypatch: pytest.MonkeyPatch, *, task_row=None, draft_row=None):
    fake_db = _FakeRouteDB()
    company = SimpleNamespace(id=COMPANY_ID, name="Philixa Test", identity="ident-1")
    created_calls: list[dict] = []
    resumed_calls: list[dict] = []

    async def _fake_scoped_task(_db, principal, ident, lock=False):
        if not task_row or ident != task_row.id:
            raise HTTPException(404, "Task unavailable.")
        if task_row.organization_id != principal.organization_id or task_row.user_id != principal.user_id:
            raise HTTPException(404, "Task unavailable.")
        return task_row

    async def _fake_scoped_draft(_db, principal, ident, lock=False):
        if not draft_row or ident != draft_row.id:
            raise HTTPException(404, "Draft unavailable.")
        if draft_row.organization_id != principal.organization_id or draft_row.user_id != principal.user_id:
            raise HTTPException(404, "Draft unavailable.")
        return draft_row

    async def _fake_company_for(_db, _p, cid):
        if cid != COMPANY_ID:
            raise HTTPException(404, "Company unavailable.")
        return company

    async def _fake_create(db, principal, request, *, routing_seed=None, provider=None, routing_decision=None):
        created_calls.append(
            {
                "request": request,
                "routing_seed": routing_seed,
                "provider": provider,
                "routing_decision": routing_decision,
            }
        )
        return {"task_id": "1" * 32, "task_revision": 0, "status": "queued", "response": "Task queued."}

    async def _fake_resume(db, principal, ident, request, *, routing_seed=None, routing_decision=None):
        resumed_calls.append(
            {
                "task_id": ident,
                "request": request,
                "routing_seed": routing_seed,
                "routing_decision": routing_decision,
            }
        )
        return {"task_id": ident, "task_revision": 1, "status": "queued", "response": "Task resumed."}

    monkeypatch.setenv("PHILIXA_INTENT_ROUTER_ENABLED", "1")
    monkeypatch.setenv("PHILIXA_TASK_AGENT_ENABLED", "1")
    monkeypatch.setattr("app.jobs.task_agent_jobs.principal_for", AsyncMock(return_value=_principal()))
    monkeypatch.setattr(task_agent_service, "scoped", _fake_scoped_task)
    monkeypatch.setattr(task_agent_service, "create", _fake_create)
    monkeypatch.setattr(task_agent_service, "resume", _fake_resume)
    monkeypatch.setattr("app.services.purchase.purchase_draft_service.scoped_draft", _fake_scoped_draft)
    monkeypatch.setattr("app.services.purchase.purchase_draft_service.company_for", _fake_company_for)
    monkeypatch.setattr(
        "app.services.purchase.purchase_draft_service.list_companies",
        AsyncMock(return_value={"companies": [{"id": COMPANY_ID, "name": "Philixa Test"}]}),
    )
    monkeypatch.setattr("app.services.agent.task_agent_selection.offers", lambda _t: [])
    monkeypatch.setattr(business_router, "reserve_model", AsyncMock())
    return fake_db, created_calls, resumed_calls


def _make_task_and_draft(*, status: str = "needs_input", with_draft: bool = True):
    now = datetime.now(timezone.utc)
    draft_row = None
    if with_draft:
        draft_row = SimpleNamespace(
            id=DRAFT_ID,
            organization_id="org-1",
            user_id="user-1",
            company_id=COMPANY_ID,
            document_id=None,
            revision=2,
            action_id=None,
            content={
                "party_name": "Sharma Traders",
                "invoice_number": "INV-101",
                "invoice_total": "1750.00",
                "lines": [{"item_name": "Cement", "quantity": "5", "unit": "bags", "rate": "350"}],
            },
        )
    task_row = AgentTask(
        id=TASK_ID,
        organization_id="org-1",
        user_id="user-1",
        company_id=COMPANY_ID,
        request_id="req-task-00000001",
        request_hash="h" * 64,
        revision=3,
        status=status,
        state={
            "messages": ["5 bags cement Sharma Traders se"],
            "draft_id": DRAFT_ID if with_draft else None,
            "company_identity": "ident-1",
            "observations": [],
            "executions": [],
        },
        created_at=now,
        updated_at=now,
    )
    return task_row, draft_row


def test_business_router_typed_create_masters_control_routes_and_validates_context(
    monkeypatch: pytest.MonkeyPatch,
):
    assert "create_masters" in str(business_command_service.Intent)

    async def _run():
        task_row, draft_row = _make_task_and_draft(status="needs_input", with_draft=True)
        fake_db, created_calls, resumed_calls = _setup_router_env(
            monkeypatch, task_row=task_row, draft_row=draft_row
        )
        classify_mock = AsyncMock(side_effect=AssertionError("Typed control must not call model"))
        monkeypatch.setattr("app.services.routing.intent_router_model.classify", classify_mock)

        req = CommandRequest(
            request_id=secrets.token_hex(16),
            text="Haan, Tally me missing stock/supplier master bana do.",
            intent="create_masters",
            task_id=TASK_ID,
            expected_revision=3,
        )
        result = await business_router.route(fake_db, _principal(), req)
        assert result["task_id"] == TASK_ID
        assert not created_calls
        assert len(resumed_calls) == 1
        resumed = resumed_calls[0]
        assert resumed["routing_seed"]["tool"] == "create_tally_masters"
        assert resumed["routing_seed"]["arguments"] == {
            "draft_id": DRAFT_ID,
            "create_supplier": True,
            "create_items": True,
        }
        assert resumed["routing_decision"]["intent"] == "master_creation"
        assert resumed["routing_decision"]["reason"] == "typed_create_masters"
        assert resumed["routing_decision"]["master_targets"] == ["supplier", "items"]
        classify_mock.assert_not_awaited()

        # Non-continuable or missing draft -> HTTP 409
        task_no_draft, _ = _make_task_and_draft(status="needs_input", with_draft=False)
        fake_db2, _, resumed2 = _setup_router_env(monkeypatch, task_row=task_no_draft, draft_row=None)
        with pytest.raises(HTTPException) as missing_draft_err:
            await business_router.route(
                fake_db2,
                _principal(),
                CommandRequest(
                    request_id=secrets.token_hex(16),
                    text="Create masters",
                    intent="create_masters",
                    task_id=TASK_ID,
                    expected_revision=3,
                ),
            )
        assert missing_draft_err.value.status_code == 409
        assert not resumed2

        task_completed, draft2 = _make_task_and_draft(status="completed", with_draft=True)
        fake_db3, _, resumed3 = _setup_router_env(monkeypatch, task_row=task_completed, draft_row=draft2)
        with pytest.raises(HTTPException) as completed_err:
            await business_router.route(
                fake_db3,
                _principal(),
                CommandRequest(
                    request_id=secrets.token_hex(16),
                    text="Create masters",
                    intent="create_masters",
                    task_id=TASK_ID,
                    expected_revision=3,
                ),
            )
        assert completed_err.value.status_code == 409
        assert not resumed3

    asyncio.run(_run())


def test_business_router_passes_routing_decision_and_restrictions_to_create_and_resume(
    monkeypatch: pytest.MonkeyPatch,
):
    async def _run():
        # create() path with restrictions=['no_posting']
        fake_db, created_calls, _ = _setup_router_env(monkeypatch)
        create_dec = RouteDecision(
            intent="purchase",
            relation="standalone",
            handler="agent",
            restrictions=["no_posting"],
            reason="semantic_purchase",
        )
        monkeypatch.setattr(
            "app.services.routing.intent_router_model.classify",
            AsyncMock(return_value=(create_dec, {"total_tokens": 20})),
        )
        await business_router.route(
            fake_db,
            _principal(),
            CommandRequest(
                request_id=secrets.token_hex(16),
                text="5 bags cement kharide Sharma Traders se, abhi post mat karo",
            ),
        )
        assert len(created_calls) == 1
        assert created_calls[0]["routing_decision"] == {
            "intent": "purchase",
            "handler": "agent",
            "relation": "standalone",
            "reason": "semantic_purchase",
            "restrictions": ["no_posting"],
            "master_targets": [],
        }

        # resume() path with restrictions=['no_master_creation']
        task_row, draft_row = _make_task_and_draft(status="needs_input", with_draft=True)
        fake_db2, _, resumed_calls = _setup_router_env(
            monkeypatch, task_row=task_row, draft_row=draft_row
        )
        resume_dec = RouteDecision(
            intent="correction",
            relation="continue_current",
            handler="domain_continuation",
            target_task_id=TASK_ID,
            restrictions=["no_master_creation"],
            reason="semantic_correction",
        )
        monkeypatch.setattr(
            "app.services.routing.intent_router_model.classify",
            AsyncMock(return_value=(resume_dec, {"total_tokens": 25})),
        )
        await business_router.route(
            fake_db2,
            _principal(),
            CommandRequest(
                request_id=secrets.token_hex(16),
                text="Rate 340 kar do, koi master mat banana",
                task_id=TASK_ID,
                expected_revision=3,
            ),
        )
        assert len(resumed_calls) == 1
        assert resumed_calls[0]["routing_decision"] == {
            "intent": "correction",
            "handler": "domain_continuation",
            "relation": "continue_current",
            "reason": "semantic_correction",
            "restrictions": ["no_master_creation"],
            "master_targets": [],
        }

    asyncio.run(_run())


def test_business_router_chat_created_draft_supports_read_only_domain_document_without_mutation(
    monkeypatch: pytest.MonkeyPatch,
):
    async def _run():
        task_row, draft_row = _make_task_and_draft(status="needs_input", with_draft=True)
        before_task_state = copy.deepcopy(task_row.state)
        before_draft_content = copy.deepcopy(draft_row.content)
        before_draft_rev = draft_row.revision

        fake_db, created_calls, resumed_calls = _setup_router_env(
            monkeypatch, task_row=task_row, draft_row=draft_row
        )
        monkeypatch.setattr(
            "app.services.purchase.chat_attachments.source_context", AsyncMock(return_value=[])
        )

        read_calls: list[dict] = []

        async def _auth(_args):
            return None

        async def _exec(args):
            read_calls.append(args)
            return ToolResult(
                status="needs_input",
                verified=True,
                data={
                    "draft_id": args["draft_id"],
                    "values": {"party_name": "Sharma Traders", "invoice_total": "1750.00"},
                    "response": "Supplier: Sharma Traders\nBill total ₹: 1750.00\nKoi master/Tally entry nahi hui.",
                },
            )

        read_tool = Tool("read_bill_fields", "Read bill fields", _BillFieldsArgs, "read", _auth, _exec)
        master_tool = Tool(
            "create_tally_masters",
            "Create masters",
            _CreateMastersArgs,
            "draft",
            _auth,
            AsyncMock(side_effect=AssertionError("create_tally_masters must not execute")),
        )
        monkeypatch.setattr(
            "app.services.agent.task_agent_tools.registry",
            lambda _db, _p, _cid, _st: [read_tool, master_tool],
        )

        doc_dec = RouteDecision(
            intent="document_question",
            relation="switch_topic",
            handler="domain_document",
            target_draft_id=DRAFT_ID,
            document_fields=["party_name", "invoice_total", "lines"],
            restrictions=["no_master_creation", "no_draft_mutation"],
            reason="semantic_document_question",
        )
        monkeypatch.setattr(
            "app.services.routing.intent_router_model.classify",
            AsyncMock(return_value=(doc_dec, {"total_tokens": 30})),
        )

        result = await business_router.route(
            fake_db,
            _principal(),
            CommandRequest(
                request_id=secrets.token_hex(16),
                text="Do not create any supplier or item; just show the current bill",
                task_id=TASK_ID,
            ),
        )

        assert result["response_kind"] == "document_answer"
        assert "Sharma Traders" in result["response"]
        assert read_calls == [
            {"draft_id": DRAFT_ID, "fields": ["party_name", "invoice_total", "lines"]}
        ]
        assert not created_calls and not resumed_calls
        assert task_row.state == before_task_state
        assert draft_row.content == before_draft_content
        assert draft_row.revision == before_draft_rev
        assert draft_row.action_id is None

    asyncio.run(_run())


def test_business_router_preserves_non_mutation_provider_retry_stale_rev_and_isolation(
    monkeypatch: pytest.MonkeyPatch,
):
    async def _run():
        task_row, draft_row = _make_task_and_draft(status="needs_input", with_draft=True)
        before_state = copy.deepcopy(task_row.state)
        before_draft = copy.deepcopy(draft_row.content)
        fake_db, created_calls, resumed_calls = _setup_router_env(
            monkeypatch, task_row=task_row, draft_row=draft_row
        )

        # 1. Help / explanation / ambiguous input do NOT create or mutate tasks/drafts
        help_dec = RouteDecision(
            intent="help",
            relation="switch_topic",
            handler="direct_reply",
            conversational_reply="Main Tally me supplier create karne ke steps samjha sakti hoon.",
            reason="semantic_help",
        )
        monkeypatch.setattr(
            "app.services.routing.intent_router_model.classify",
            AsyncMock(return_value=(help_dec, {})),
        )
        help_res = await business_router.route(
            fake_db,
            _principal(),
            CommandRequest(
                request_id=secrets.token_hex(16),
                text="Explain how to create a supplier in Tally",
                task_id=TASK_ID,
            ),
        )
        assert help_res["response_kind"] == "product_help"
        assert "task_id" not in help_res

        ambig_res = await business_router.route(
            fake_db,
            _principal(),
            CommandRequest(request_id=secrets.token_hex(16), text="iska", task_id=TASK_ID),
        )
        assert ambig_res["response_kind"] == "routing_clarification"
        assert "task_id" not in ambig_res
        assert task_row.state == before_state
        assert draft_row.content == before_draft
        assert not created_calls and not resumed_calls

        # 2. Provider failure & explicit routing retry
        monkeypatch.setattr(
            "app.services.routing.intent_router_model.classify",
            AsyncMock(side_effect=EngineRequestError("provider_http_error", 503)),
        )
        failed = await business_router.route(
            fake_db,
            _principal(),
            CommandRequest(request_id=secrets.token_hex(16), text="Show supplier purchases"),
        )
        assert failed["issues"][0]["code"] == "provider_temporarily_unavailable"
        assert failed["can_retry_routing"] is True
        assert "task_id" not in failed

        monkeypatch.setattr(
            "app.services.routing.intent_router_model.classify",
            AsyncMock(return_value=(help_dec, {})),
        )
        retry_id = secrets.token_hex(16)
        retried = await business_router.retry(fake_db, _principal(), failed["route_id"], retry_id)
        retried_replay = await business_router.retry(fake_db, _principal(), failed["route_id"], retry_id)
        assert retried == retried_replay
        assert retried["response_kind"] == "product_help"

        # 3. Stale revision -> HTTP 409
        with pytest.raises(HTTPException) as stale_err:
            await business_router.route(
                fake_db,
                _principal(),
                CommandRequest(
                    request_id=secrets.token_hex(16),
                    text="Create masters",
                    intent="create_masters",
                    task_id=TASK_ID,
                    expected_revision=99,
                ),
            )
        assert stale_err.value.status_code == 409

        # 4. Cross-workspace isolation -> HTTP 404
        other_principal = _principal(org_id="org-other")
        with pytest.raises(HTTPException) as iso_task_err:
            await business_router.route(
                fake_db,
                other_principal,
                CommandRequest(
                    request_id=secrets.token_hex(16),
                    text="help",
                    task_id=TASK_ID,
                ),
            )
        assert iso_task_err.value.status_code == 404

        with pytest.raises(HTTPException) as iso_status_err:
            await business_router.status(fake_db, other_principal, failed["route_id"])
        assert iso_status_err.value.status_code == 404

    asyncio.run(_run())


def test_task_agent_service_create_and_resume_persist_and_reset_routing_decision(
    monkeypatch: pytest.MonkeyPatch,
):
    async def _run():
        now = datetime.now(timezone.utc)
        company = SimpleNamespace(id=COMPANY_ID, name="Philixa Test", identity="ident-1")
        stored_tasks: dict[str, AgentTask] = {}
        added_runs: list = []

        class _SvcDB:
            def add(self, obj):
                added_runs.append(obj)

            async def execute(self, stmt):
                params = stmt.compile().params
                t = AgentTask(
                    id=params["id"],
                    organization_id=params["organization_id"],
                    user_id=params["user_id"],
                    company_id=params.get("company_id"),
                    request_id=params["request_id"],
                    request_hash=params["request_hash"],
                    revision=params["revision"],
                    status=params["status"],
                    state=copy.deepcopy(params["state"]),
                    created_at=params["created_at"],
                    updated_at=params["updated_at"],
                )
                stored_tasks[t.id] = t
                return SimpleNamespace()

            async def scalar(self, stmt):
                params = stmt.compile().params
                req_id = params.get("request_id_1")
                for row in stored_tasks.values():
                    if row.request_id == req_id:
                        return row
                return None

            async def commit(self):
                return None

            async def refresh(self, _row):
                return None

        monkeypatch.setenv("PHILIXA_TASK_AGENT_ENABLED", "1")
        monkeypatch.setattr("app.services.purchase.purchase_draft_service.company_for", AsyncMock(return_value=company))
        monkeypatch.setattr("app.ai.engine_manager.get_active_engine", AsyncMock(return_value="groq"))
        monkeypatch.setattr(task_agent_service, "enqueue", AsyncMock())
        monkeypatch.setattr(task_agent_service, "now", lambda: now)

        db = _SvcDB()
        rd_create = {
            "intent": "purchase",
            "handler": "agent",
            "relation": "standalone",
            "reason": "semantic_purchase",
            "restrictions": ["no_posting"],
            "master_targets": [],
        }
        created = await task_agent_service.create(
            db,
            _principal(),
            task_agent_service.TaskCreate(
                message="stock kitna hai lekin purchase entry prepare karo",
                request_id=secrets.token_hex(16),
                company_id=COMPANY_ID,
                outcome="verified_entry",
            ),
            routing_decision=rd_create,
        )
        task_row = stored_tasks[created["task_id"]]
        assert task_row.state["routing_decision"] == rd_create
        # When routing_decision is supplied, stock_read_question heuristic must not override outcome
        assert task_row.state["outcome"] == "verified_entry"

        task_row.status = "needs_input"
        task_row.state["draft_id"] = DRAFT_ID
        monkeypatch.setattr(task_agent_service, "scoped", AsyncMock(return_value=task_row))

        rd_resume = {
            "intent": "master_creation",
            "handler": "domain_continuation",
            "relation": "continue_current",
            "reason": "semantic_master_creation",
            "restrictions": [],
            "master_targets": ["supplier"],
        }
        await task_agent_service.resume(
            db,
            _principal(),
            task_row.id,
            task_agent_service.TaskResume(
                expected_revision=0,
                request_id=secrets.token_hex(16),
                message="Please create missing supplier",
            ),
            routing_decision=rd_resume,
        )
        assert task_row.state["routing_decision"] == rd_resume

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. task_agent_runtime.run() & task_agent_model.py invariants
# ---------------------------------------------------------------------------


def test_runtime_never_seeds_create_tally_masters_from_raw_message_text():
    async def _run():
        master_exec = AsyncMock(side_effect=AssertionError("Must not auto-seed create_tally_masters"))
        read_exec = AsyncMock(return_value=ToolResult(status="ok", data={"draft_id": DRAFT_ID}))
        choose_calls = 0

        async def _auth(_args):
            return None

        async def _persist(_state):
            return None

        async def _budget():
            return None

        async def _choose(state, schemas):
            nonlocal choose_calls
            choose_calls += 1
            return {
                "kind": "needs_input",
                "tool": None,
                "arguments": {},
                "summary": "internal planner rationale",
                "user_response": "Kya aap missing supplier create karna chahte hain?",
            }

        tools = [
            Tool("create_tally_masters", "Create masters", _CreateMastersArgs, "draft", _auth, master_exec),
            Tool("read_purchase_draft", "Read draft", _DraftIdArgs, "read", _auth, read_exec),
        ]

        for msg in (
            "Please create the missing supplier in Tally",
            "Can you create a supplier in Tally?",
            "Do not create any supplier or item; just show the current bill",
        ):
            choose_calls = 0
            result = await task_agent_runtime.run(
                {
                    "messages": [msg],
                    "draft_id": DRAFT_ID,
                    "draft_revision": 1,
                    "company_id": COMPANY_ID,
                    "executions": [],
                    "observations": [],
                },
                tools,
                _choose,
                _persist,
                _budget,
            )
            assert choose_calls == 1
            assert result["model_rounds"] == 1
            master_exec.assert_not_awaited()

    asyncio.run(_run())


def test_runtime_enforces_routing_restrictions_deterministically():
    async def _run():
        async def _auth(_args):
            return None

        async def _persist(_state):
            return None

        async def _budget():
            return None

        master_exec = AsyncMock(side_effect=AssertionError("create_tally_masters blocked"))
        preview_exec = AsyncMock(side_effect=AssertionError("purchase_preview blocked"))
        create_exec = AsyncMock(side_effect=AssertionError("create_purchase_draft blocked"))
        write_exec = AsyncMock(side_effect=AssertionError("write tool blocked"))
        read_exec = AsyncMock(return_value=ToolResult(status="ok", verified=True, data={"response": "OK"}))

        tools = [
            Tool("read_purchase_draft", "Read draft", _DraftIdArgs, "read", _auth, read_exec),
            Tool("read_stock", "Read stock", _EmptyArgs, "read", _auth, read_exec),
            Tool("create_purchase_draft", "Create draft", _EmptyArgs, "draft", _auth, create_exec),
            Tool("create_tally_masters", "Create masters", _CreateMastersArgs, "draft", _auth, master_exec),
            Tool("purchase_preview", "Preview", _DraftIdArgs, "draft", _auth, preview_exec),
            Tool("evaluate_automation", "Auto", _DraftIdArgs, "write", _auth, write_exec),
        ]

        # 1. no_master_creation removes create_tally_masters from schemas & blocks execution
        seen_names_1: list[str] = []

        async def _choose_no_master(state, schemas):
            seen_names_1[:] = [s["name"] for s in schemas]
            return {
                "kind": "tool",
                "tool": "create_tally_masters",
                "arguments": {"draft_id": DRAFT_ID},
                "summary": "Force master creation",
            }

        with pytest.raises(ValueError):
            await task_agent_runtime.run(
                {
                    "messages": ["Show bill"],
                    "draft_id": DRAFT_ID,
                    "company_id": COMPANY_ID,
                    "routing_decision": {"intent": "document_question", "restrictions": ["no_master_creation"]},
                    "executions": [],
                    "observations": [],
                },
                tools,
                _choose_no_master,
                _persist,
                _budget,
            )
        assert "create_tally_masters" not in seen_names_1
        assert "read_purchase_draft" in seen_names_1
        master_exec.assert_not_awaited()

        # 2. no_posting removes purchase_preview from schemas & blocks execution
        seen_names_2: list[str] = []

        async def _choose_no_post(state, schemas):
            seen_names_2[:] = [s["name"] for s in schemas]
            return {
                "kind": "tool",
                "tool": "purchase_preview",
                "arguments": {"draft_id": DRAFT_ID},
                "summary": "Force preview",
            }

        with pytest.raises(ValueError):
            await task_agent_runtime.run(
                {
                    "messages": ["Save draft only"],
                    "draft_id": DRAFT_ID,
                    "company_id": COMPANY_ID,
                    "routing_decision": {"intent": "purchase", "restrictions": ["no_posting"]},
                    "executions": [],
                    "observations": [],
                },
                tools,
                _choose_no_post,
                _persist,
                _budget,
            )
        assert "purchase_preview" not in seen_names_2
        preview_exec.assert_not_awaited()

        # 3. no_draft_mutation leaves ONLY effect == 'read' tools
        seen_names_3: list[str] = []

        async def _choose_read_only(state, schemas):
            seen_names_3[:] = [s["name"] for s in schemas]
            return {
                "kind": "tool",
                "tool": "create_purchase_draft",
                "arguments": {},
                "summary": "Force draft mutation",
            }

        with pytest.raises(ValueError):
            await task_agent_runtime.run(
                {
                    "messages": ["Do not mutate draft"],
                    "draft_id": DRAFT_ID,
                    "company_id": COMPANY_ID,
                    "routing_decision": {"intent": "document_question", "restrictions": ["no_draft_mutation"]},
                    "executions": [],
                    "observations": [],
                },
                tools,
                _choose_read_only,
                _persist,
                _budget,
            )
        assert set(seen_names_3) == {"read_purchase_draft", "read_stock"}
        create_exec.assert_not_awaited()
        write_exec.assert_not_awaited()

    asyncio.run(_run())


def test_planner_context_includes_routing_decision():
    state = {
        "messages": ["Do not create masters; show bill"],
        "company_id": COMPANY_ID,
        "draft_id": DRAFT_ID,
        "routing_decision": {
            "intent": "document_question",
            "restrictions": ["no_master_creation"],
        },
    }
    ctx = json.loads(task_agent_model.planner_context(state, []))
    assert ctx["task"]["routing_decision"] == state["routing_decision"]


def test_runtime_public_response_never_falls_back_to_internal_summary():
    async def _run():
        async def _persist(_state):
            return None

        async def _budget():
            return None

        for kind in ("needs_input", "needs_approval", "finish"):
            secret_rationale = "INTERNAL_PROSE_DO_NOT_LEAK_USER_WANTS_X"

            async def _choose(_state, _schemas, _k=kind, _s=secret_rationale):
                return {
                    "kind": _k,
                    "tool": None,
                    "arguments": {},
                    "summary": _s,
                    "user_response": "",
                }

            result = await task_agent_runtime.run(
                {"messages": ["explain"], "executions": [], "observations": []},
                [],
                _choose,
                _persist,
                _budget,
            )
            assert secret_rationale not in result["summary"]
            if kind == "needs_approval":
                assert result["status"] == "needs_input"

        async def _choose_user_reply(_state, _schemas):
            return {
                "kind": "needs_input",
                "tool": None,
                "arguments": {},
                "summary": "INTERNAL_NOTE",
                "user_response": "Kya main Sharma Traders ke liye ledger preview banau?",
            }

        explicit = await task_agent_runtime.run(
            {"messages": ["create?"], "executions": [], "observations": []},
            [],
            _choose_user_reply,
            _persist,
            _budget,
        )
        assert explicit["summary"] == "Kya main Sharma Traders ke liye ledger preview banau?"
        assert "INTERNAL_NOTE" not in explicit["summary"]

    asyncio.run(_run())


def test_seed_entry_context_respects_routing_decision_and_no_draft_mutation():
    from app.jobs.task_agent_jobs import seed_entry_context

    # 1. With routing_decision + no_draft_mutation -> never scans raw messages or mutates outcome/seed
    state_restricted = {
        "messages": ["is bill ki entry karo", "Do not create any supplier or item; just show the current bill"],
        "draft_id": DRAFT_ID,
        "attachment_document_ids": [DOC_ID],
        "outcome": "answer",
        "tool_groups": ["documents"],
        "executions": [],
        "routing_decision": {
            "intent": "document_question",
            "restrictions": ["no_master_creation", "no_draft_mutation"],
        },
    }
    seed_entry_context(state_restricted)
    assert state_restricted["outcome"] == "answer"
    assert "purchase" not in state_restricted["tool_groups"]
    assert "routing_first_step" not in state_restricted

    # 2. With routing_decision.intent == 'help' -> raw bill keywords do not trigger seeding
    state_help = {
        "messages": ["Tally me bill entry kaise karte hain?"],
        "draft_id": DRAFT_ID,
        "attachment_document_ids": [DOC_ID],
        "outcome": "answer",
        "tool_groups": ["documents"],
        "executions": [],
        "routing_decision": {"intent": "help", "restrictions": []},
    }
    seed_entry_context(state_help)
    assert state_help["outcome"] == "answer"
    assert "routing_first_step" not in state_help

    # 3. With routing_decision.intent == 'bill_processing' -> seeds purchase_context for attachment task
    state_entry = {
        "messages": ["is bill ki entry karo"],
        "draft_id": DRAFT_ID,
        "attachment_document_ids": [DOC_ID],
        "outcome": "verified_entry",
        "tool_groups": ["documents"],
        "executions": [],
        "routing_decision": {"intent": "bill_processing", "restrictions": []},
    }
    seed_entry_context(state_entry)
    assert state_entry["routing_first_step"]["tool"] == "purchase_context"
    assert state_entry["routing_first_step"]["arguments"] == {"draft_id": DRAFT_ID}


def test_real_read_bill_fields_supports_chat_created_draft_and_blocks_foreign_draft(
    monkeypatch: pytest.MonkeyPatch,
):
    from app.services.agent.task_agent_tools import registry

    async def _run():
        chat_draft = SimpleNamespace(
            id=DRAFT_ID,
            company_id=COMPANY_ID,
            document_id=None,
            revision=1,
            content={
                "party_name": "Sharma Traders",
                "invoice_total": "1750.00",
                "lines": [{"item_name": "Cement", "quantity": "5", "rate": "350"}],
            },
        )
        foreign_draft = SimpleNamespace(
            id="f" * 32,
            company_id=COMPANY_ID,
            document_id=None,
            revision=0,
            content={"party_name": "Other"},
        )

        async def _fake_scoped_draft(_db, _p, ident, lock=False):
            if ident == DRAFT_ID:
                return chat_draft
            if ident == "f" * 32:
                return foreign_draft
            raise HTTPException(404, "Draft unavailable")

        monkeypatch.setattr("app.services.purchase.purchase_draft_service.scoped_draft", _fake_scoped_draft)
        monkeypatch.setattr(
            "app.services.purchase.purchase_draft_service.company_for",
            AsyncMock(return_value=SimpleNamespace(id=COMPANY_ID, name="Philixa Test")),
        )

        tools = registry(
            None,
            _principal(),
            COMPANY_ID,
            {"draft_id": DRAFT_ID, "messages": ["just show the current bill"]},
        )
        read_tool = next(t for t in tools if t.name == "read_bill_fields")
        args = read_tool.arguments.model_validate(
            {"draft_id": DRAFT_ID, "fields": ["party_name", "invoice_total"]}
        ).model_dump()
        await read_tool.authorize(args)
        res = await read_tool.execute(args)
        assert res.verified is True
        assert res.data["draft_id"] == DRAFT_ID
        assert res.data["document_id"] is None
        assert res.data["values"] == {"party_name": "Sharma Traders", "invoice_total": "1750.00"}
        assert "Current purchase draft" in res.data["response"]

        foreign_args = read_tool.arguments.model_validate(
            {"draft_id": "f" * 32, "fields": ["party_name"]}
        ).model_dump()
        with pytest.raises(HTTPException) as foreign_err:
            await read_tool.execute(foreign_args)
        assert foreign_err.value.status_code == 404

    asyncio.run(_run())
