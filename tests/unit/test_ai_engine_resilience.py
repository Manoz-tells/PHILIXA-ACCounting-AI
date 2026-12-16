import asyncio
import io
import json
import urllib.error
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from xml.etree import ElementTree as ET

import arq.connections
from fastapi import HTTPException
from langgraph.checkpoint.memory import MemorySaver
import pytest
from pydantic import BaseModel

from app.ai import groq_gateway
from app.ai.groq_gateway import QuotaDeferred
import app.database.session as db_session
from app.jobs import task_agent_jobs
from app.jobs.task_agent_jobs import quota_wait
from app.models.groq_quota import GroqQuotaCooldown, GroqQuotaRequest
from app.ai import engine_manager as ai_engine_manager
from app.services.routing import intent_router, intent_router_model
from app.services.purchase import master_creation_service, purchase_agent, purchase_checkpoint, purchase_conversation, purchase_memory_service, purchase_native_context, repeat_purchase
from app.services.agent import task_agent_model, task_agent_runtime, task_agent_service, task_agent_tools
from app.ai.engine_manager import EngineRequestError, call_gemini_json
from app.services.agent.task_agent_model import AgentProviderUnavailable


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict | None = None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self) -> dict:
        return self._payload


def _gemini_ok_payload(text: str = '{"intent": "general_chat"}') -> dict:
    return {
        "candidates": [
            {
                "finishReason": "STOP",
                "content": {"parts": [{"text": text}]},
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 12,
            "candidatesTokenCount": 6,
            "totalTokenCount": 18,
        },
    }


def _patch_gemini_client(monkeypatch: pytest.MonkeyPatch, responses: list[_FakeResponse]) -> list[str]:
    called_urls: list[str] = []
    queue = list(responses)

    class _FakeClient:
        async def post(self, url: str, **kwargs):
            called_urls.append(url)
            return queue.pop(0)

    class _FakeClientCM:
        async def __aenter__(self):
            return _FakeClient()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr(
        ai_engine_manager,
        "get_settings",
        lambda: SimpleNamespace(gemini_api_key="test-gemini-key"),
    )
    monkeypatch.setattr(ai_engine_manager, "gemini_client", lambda: _FakeClientCM())
    return called_urls


def test_gemini_503_falls_back_to_flash_model(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PHILIXA_GEMINI_MODEL", "gemini-3.5-flash-lite")
    monkeypatch.setenv("PHILIXA_GEMINI_FALLBACK_MODEL", "gemini-2.5-flash")
    called_urls = _patch_gemini_client(
        monkeypatch,
        [_FakeResponse(503), _FakeResponse(200, _gemini_ok_payload())],
    )

    output, usage = asyncio.run(call_gemini_json("sys", "user", timeout_seconds=8))

    assert output == '{"intent": "general_chat"}'
    assert usage["provider"] == "gemini"
    assert usage["model"] == "gemini-2.5-flash"
    assert usage["attempts"] == 2
    assert len(called_urls) == 2
    assert called_urls[0].endswith("/models/gemini-3.5-flash-lite:generateContent")
    assert called_urls[1].endswith("/models/gemini-2.5-flash:generateContent")


@pytest.mark.parametrize("status_code", [401, 403, 429])
def test_gemini_non_transient_errors_do_not_retry(monkeypatch: pytest.MonkeyPatch, status_code: int):
    monkeypatch.setenv("PHILIXA_GEMINI_MODEL", "gemini-3.5-flash-lite")
    monkeypatch.setenv("PHILIXA_GEMINI_FALLBACK_MODEL", "gemini-2.5-flash")
    called_urls = _patch_gemini_client(monkeypatch, [_FakeResponse(status_code)])

    with pytest.raises(EngineRequestError) as exc_info:
        asyncio.run(call_gemini_json("sys", "user", timeout_seconds=8))

    assert exc_info.value.code == "provider_http_error"
    assert exc_info.value.status == status_code
    assert len(called_urls) == 1


def test_gemini_503_on_primary_and_fallback_raises(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PHILIXA_GEMINI_MODEL", "gemini-3.5-flash-lite")
    monkeypatch.setenv("PHILIXA_GEMINI_FALLBACK_MODEL", "gemini-2.5-flash")
    called_urls = _patch_gemini_client(
        monkeypatch,
        [_FakeResponse(503), _FakeResponse(503)],
    )

    with pytest.raises(EngineRequestError) as exc_info:
        asyncio.run(call_gemini_json("sys", "user", timeout_seconds=8))

    assert exc_info.value.code == "provider_http_error"
    assert exc_info.value.status == 503
    assert len(called_urls) == 2


def test_agent_provider_unavailable_503_messages():
    gemini_err = AgentProviderUnavailable(503, provider="gemini")
    groq_err = AgentProviderUnavailable(503, provider="groq")

    assert gemini_err.code == "provider_unavailable"
    assert "503" in gemini_err.safe_message
    assert "Gemini" in gemini_err.safe_message

    assert groq_err.code == "provider_unavailable"
    assert "503" in groq_err.safe_message
    assert "Groq" in groq_err.safe_message


class _FakeQuotaStore:
    def __init__(self):
        self.requests: dict[str, GroqQuotaRequest] = {}
        self.cooldowns: dict[str, GroqQuotaCooldown] = {}


class _FakeQuotaSession:
    def __init__(self, store: _FakeQuotaStore):
        self._store = store

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def begin(self):
        return self

    def execute(self, *args, **kwargs):
        return None

    def get(self, model, key):
        if model is GroqQuotaCooldown:
            return self._store.cooldowns.get(key)
        if model is GroqQuotaRequest:
            return self._store.requests.get(key)
        raise AssertionError(f"Unexpected model lookup: {model}")

    def add(self, obj):
        if isinstance(obj, GroqQuotaCooldown):
            self._store.cooldowns[obj.bucket] = obj
        elif isinstance(obj, GroqQuotaRequest):
            self._store.requests[obj.id] = obj
        else:
            raise AssertionError(f"Unexpected object: {type(obj)}")

    def scalars(self, stmt):
        rows = list(self._store.requests.values())
        for criterion in stmt._where_criteria:
            col = criterion.left.key
            expected = criterion.right.value
            op = criterion.operator
            rows = [row for row in rows if op(getattr(row, col), expected)]
        return rows


def _patch_quota_store(monkeypatch: pytest.MonkeyPatch, initial_now: datetime):
    store = _FakeQuotaStore()
    clock = [initial_now]
    monkeypatch.setenv("PHILIXA_GROQ_RPM", "30")
    monkeypatch.setenv("PHILIXA_GROQ_TPM", "8000")
    monkeypatch.setenv("PHILIXA_GROQ_RPD", "1000")
    monkeypatch.setenv("PHILIXA_GROQ_TPD", "200000")
    monkeypatch.setattr(groq_gateway, "Session", lambda _eng: _FakeQuotaSession(store))
    monkeypatch.setattr(groq_gateway, "engine", lambda: object())
    monkeypatch.setattr(groq_gateway, "now", lambda: clock[0])
    return store, clock


def test_groq_admit_succeeds_immediately_after_provider_reset_window(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 11, 25, 1, 10, 0, tzinfo=timezone.utc)
    store, clock = _patch_quota_store(monkeypatch, t0)
    bucket = "a" * 64

    ident1 = groq_gateway.admit(bucket, 3500)
    groq_gateway.settle(
        ident1,
        bucket,
        {"total_tokens": 3500},
        {"x-ratelimit-remaining-tokens": "4500", "x-ratelimit-reset-tokens": "13s"},
        200,
        0.2,
    )

    clock[0] = t0 + timedelta(seconds=1)
    with pytest.raises(QuotaDeferred) as caught:
        groq_gateway.admit(bucket, 4800)
    assert caught.value.reason == "minute_quota"
    assert caught.value.retry_at == t0 + timedelta(seconds=13.5)

    clock[0] = t0 + timedelta(seconds=14)
    ident2 = groq_gateway.admit(bucket, 4800)
    assert ident2 in store.requests
    assert store.requests[ident2].status == "reserved"


def test_groq_zero_second_reset_keeps_rolling_fallback(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 11, 25, 1, 10, 0, tzinfo=timezone.utc)
    _store, _clock = _patch_quota_store(monkeypatch, t0)
    bucket = "b" * 64

    ident1 = groq_gateway.admit(bucket, 6500)
    groq_gateway.settle(
        ident1,
        bucket,
        {"total_tokens": 6500},
        {"x-ratelimit-remaining-tokens": "7000", "x-ratelimit-reset-tokens": "0s"},
        200,
        0.05,
    )

    with pytest.raises(QuotaDeferred) as caught:
        groq_gateway.admit(bucket, 1000)
    assert caught.value.reason == "minute_quota"


def test_groq_post_reset_still_blocks_concurrent_inflight_reservations(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 11, 25, 1, 10, 0, tzinfo=timezone.utc)
    store, clock = _patch_quota_store(monkeypatch, t0)
    bucket = "c" * 64

    ident1 = groq_gateway.admit(bucket, 3500)
    groq_gateway.settle(
        ident1,
        bucket,
        {"total_tokens": 3500},
        {"x-ratelimit-remaining-tokens": "4500", "x-ratelimit-reset-tokens": "13s"},
        200,
        0.2,
    )

    clock[0] = t0 + timedelta(seconds=14)
    ident2 = groq_gateway.admit(bucket, 4800)
    assert store.requests[ident2].status == "reserved"

    with pytest.raises(QuotaDeferred) as caught:
        groq_gateway.admit(bucket, 4000)
    assert caught.value.reason == "minute_quota"


def test_quota_wait_message_and_deadline():
    stamp = datetime(2026, 11, 25, 1, 10, 0, tzinfo=timezone.utc)
    exc1 = QuotaDeferred("minute_quota", stamp + timedelta(seconds=14), sent=False)

    first = quota_wait({}, exc1, stamp)
    assert first["status"] == "waiting_context"
    assert first["wait_reason"] == "minute_quota"
    assert "rate limit" in first["summary"].lower()
    assert "gemini" in first["summary"].lower()
    assert first["auto_resume_until"] == (stamp + timedelta(seconds=120)).isoformat()

    exc2 = QuotaDeferred("minute_quota", stamp + timedelta(seconds=130), sent=False)
    second = quota_wait(first, exc2, stamp + timedelta(seconds=121))
    assert second["auto_resume_until"] == first["auto_resume_until"]
    assert second["status"] == "needs_input"
    assert "provider_retry_at" not in second


def test_groq_estimate_calibrated_for_low_reasoning_json_schema():
    router_payload = intent_router_model.payload(
        "maine 5 laptop kharide Sharma Traders se",
        {"recent_messages": [], "company_id": "c1"},
    )
    assert groq_gateway.estimate(router_payload) < 3000

    state = {
        "messages": ["maine 5 laptop kharide Sharma Traders se"],
        "outcome": "verified_entry",
        "company_id": "c1",
        "tool_groups": ["purchase"],
    }
    tools = task_agent_runtime.available_tools(
        state,
        task_agent_tools.registry(None, None, "c1", state),
    )
    schemas = [
        {"name": t.name, "description": t.description, "parameters": t.arguments.model_json_schema()}
        for t in tools
    ]
    agent_payload = task_agent_model.request_payload(state, schemas)
    agent_est = groq_gateway.estimate(agent_payload)
    assert agent_est < 4000
    assert groq_gateway.estimate(router_payload) + agent_est < 7000

    plain_payload = {
        "model": "openai/gpt-oss-20b",
        "messages": [{"role": "user", "content": "hi"}],
        "max_completion_tokens": 2048,
    }
    assert groq_gateway.estimate(plain_payload) >= 256 + 2048


def test_groq_429_parses_body_try_again_duration(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 11, 25, 1, 10, 0, tzinfo=timezone.utc)
    _patch_quota_store(monkeypatch, t0)

    def _raise_429(*args, **kwargs):
        raise urllib.error.HTTPError(
            "https://api.groq.com/openai/v1/chat/completions",
            429,
            "Too Many Requests",
            {},
            io.BytesIO(b'{"error":{"message":"Rate limit reached. Please try again in 14.25s."}}'),
        )

    monkeypatch.setattr(groq_gateway.urllib.request, "urlopen", _raise_429)

    with pytest.raises(QuotaDeferred) as caught:
        groq_gateway.request(
            "https://api.groq.com/openai/v1/chat/completions",
            {
                "model": "openai/gpt-oss-20b",
                "messages": [{"role": "user", "content": "hi"}],
                "max_completion_tokens": 100,
            },
            {"Authorization": "Bearer test-key"},
            5,
        )

    assert caught.value.reason == "minute_quota"
    delay_s = (caught.value.retry_at - t0).total_seconds()
    assert 14 <= delay_s <= 16


def test_groq_503_without_retry_after_waits_15s(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 11, 25, 1, 10, 0, tzinfo=timezone.utc)
    _patch_quota_store(monkeypatch, t0)

    def _raise_503(*args, **kwargs):
        raise urllib.error.HTTPError(
            "https://api.groq.com/openai/v1/chat/completions",
            503,
            "Service Unavailable",
            {},
            io.BytesIO(b"{}"),
        )

    monkeypatch.setattr(groq_gateway.urllib.request, "urlopen", _raise_503)

    with pytest.raises(QuotaDeferred) as caught:
        groq_gateway.request(
            "https://api.groq.com/openai/v1/chat/completions",
            {
                "model": "openai/gpt-oss-20b",
                "messages": [{"role": "user", "content": "hi"}],
                "max_completion_tokens": 100,
            },
            {"Authorization": "Bearer test-key"},
            5,
        )

    assert caught.value.reason == "provider_unavailable"
    delay_s = (caught.value.retry_at - t0).total_seconds()
    assert 14 <= delay_s <= 16


def test_intent_router_fails_over_from_groq_quota_to_gemini(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PHILIXA_CROSS_PROVIDER_FAILOVER", "1")
    settings = SimpleNamespace(
        ai_api_key="groq-test-key",
        groq_api_key="",
        ai_economy_model="openai/gpt-oss-20b",
        gemini_api_key="gemini-test-key",
    )
    monkeypatch.setattr(intent_router_model, "ready", lambda: True)
    monkeypatch.setattr(intent_router_model, "get_settings", lambda: settings)
    monkeypatch.setattr(groq_gateway, "enabled", lambda: True)
    monkeypatch.setattr(
        intent_router_model,
        "GroqProvider",
        lambda _s: SimpleNamespace(base_url="https://api.groq.com/openai/v1/chat/completions"),
    )

    async def _active_groq():
        return "groq"

    monkeypatch.setattr(ai_engine_manager, "get_active_engine", _active_groq)

    def _raise_quota(*args, **kwargs):
        raise QuotaDeferred("minute_quota", datetime.now(timezone.utc) + timedelta(seconds=20))

    monkeypatch.setattr(intent_router_model, "_post_json", _raise_quota)

    async def _fake_gemini(system_prompt, user_content, schema=None, timeout_seconds=12):
        return (
            json.dumps({"intent": "purchase", "context_relation": "standalone"}),
            {"provider": "gemini", "model": "gemini-2.5-flash-lite", "attempts": 1},
        )

    monkeypatch.setattr(ai_engine_manager, "call_gemini_json", _fake_gemini)

    decision, usage = asyncio.run(
        intent_router_model.classify(
            "maine 5 laptop kharide Sharma Traders se",
            {"recent_messages": [], "company_id": "c1"},
            "r" * 32,
        )
    )

    assert decision.intent == "purchase"
    assert decision.handler == "agent"
    assert usage["provider"] == "gemini"
    assert usage["failover_from"] == "groq"


def test_task_agent_choose_fails_over_from_groq_quota_to_gemini(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PHILIXA_CROSS_PROVIDER_FAILOVER", "1")
    settings = SimpleNamespace(
        ai_api_key="groq-test-key",
        groq_api_key="",
        ai_model="openai/gpt-oss-20b",
        ai_base_url="https://api.groq.com/openai/v1/chat/completions",
        ai_economy_model="groq/openai/gpt-oss-20b",
        gemini_api_key="gemini-test-key",
    )
    monkeypatch.setattr(task_agent_model, "get_settings", lambda: settings)

    def _raise_quota(*args, **kwargs):
        raise QuotaDeferred("minute_quota", datetime.now(timezone.utc) + timedelta(seconds=20))

    monkeypatch.setattr(task_agent_model, "_post_json", _raise_quota)

    async def _fake_gemini(system_prompt, user_content, schema=None, timeout_seconds=12):
        return (
            json.dumps(
                {
                    "kind": "needs_input",
                    "tool": None,
                    "arguments_json": "",
                    "summary": "Ask per unit rate",
                    "user_response": "Ek laptop ka rate kitna hai?",
                }
            ),
            {"provider": "gemini", "model": "gemini-2.5-flash-lite", "attempts": 1},
        )

    monkeypatch.setattr(ai_engine_manager, "call_gemini_json", _fake_gemini)

    decision, usage = asyncio.run(
        task_agent_model.choose(
            {
                "messages": ["maine 5 laptop kharide Sharma Traders se"],
                "provider": "groq",
                "executions": [],
                "observations": [],
            },
            [],
        )
    )

    assert decision.kind == "needs_input"
    assert decision.user_response == "Ek laptop ka rate kitna hai?"
    assert usage["provider"] == "gemini"
    assert usage["failover_from"] == "groq"


def test_create_purchase_draft_formats_missing_stock_blocker_without_extra_llm():
    class _DraftArgs(BaseModel):
        message_index: int
        updates: list[dict]

    async def _noop_auth(_args):
        return None

    async def _noop_persist(_state):
        return None

    async def _forbid(*_args, **_kwargs):
        raise AssertionError("No extra LLM or budget call expected")

    async def _exec(_args):
        return task_agent_runtime.ToolResult(
            status="needs_input",
            data={
                "draft_id": "d" * 32,
                "issues": [{"kind": "identity", "field": "0:item_name", "message": "Item missing"}],
                "proposal": {
                    "revision": 1,
                    "content": {
                        "party_name": "Sharma Traders",
                        "lines": [{"item_name": "Laptop", "quantity": 5, "unit": "Nos"}],
                    },
                },
            },
        )

    seed = {
        "kind": "tool",
        "tool": "create_purchase_draft",
        "arguments": {
            "message_index": 0,
            "updates": [
                {"path": "party_name", "value": "Sharma Traders", "quote": "Sharma Traders"},
                {"path": "lines.0.item_name", "value": "Laptop", "quote": "laptop"},
                {"path": "lines.0.quantity", "value": "5", "quote": "5"},
            ],
        },
        "summary": "Create purchase draft",
    }
    tool = task_agent_runtime.Tool(
        "create_purchase_draft",
        "Create draft",
        _DraftArgs,
        "draft",
        _noop_auth,
        _exec,
    )
    result = asyncio.run(
        task_agent_runtime.run(
            {
                "messages": ["maine 5 laptop kharide Sharma Traders se"],
                "executions": [],
                "observations": [],
                "routing_first_step": seed,
            },
            [tool],
            _forbid,
            _noop_persist,
            _forbid,
        )
    )

    assert result["model_rounds"] == 0
    assert result["status"] == "needs_input"
    assert "Laptop" in result["summary"]
    assert "purchase details check kar li hain" in result["summary"]
    assert "ka bill check kar liya hai" not in result["summary"]
    assert "stock items" in result["summary"]


def test_free_form_master_phrases_leave_fast_route_for_semantic_classifier():
    assert not hasattr(intent_router, "is_create_masters_intent")
    ctx = {"task_id": "a" * 32, "draft_id": "b" * 32, "can_continue": True, "focused": True}
    for phrase in (
        "haan add kar do",
        "add krdo",
        "stock add krdo",
        "item bana do",
        "add mat karo",
        "Can you create a supplier in Tally?",
        "Do not create any supplier or item; just show the current bill",
    ):
        assert intent_router.fast_route(phrase, ctx) is None

    decision = intent_router.RouteDecision(
        intent="master_creation",
        relation="continue_current",
        handler="domain_continuation",
        target_task_id="a" * 32,
        target_draft_id="b" * 32,
        master_targets=["supplier", "items"],
        reason="semantic_master_creation",
    )
    step = intent_router.first_step(decision, ctx)
    assert step is not None and step["tool"] == "create_tally_masters"
    with pytest.raises(ValueError):
        intent_router.RouteDecision(
            intent="master_creation",
            relation="continue_current",
            handler="domain_continuation",
            target_task_id="a" * 32,
            target_draft_id="b" * 32,
            restrictions=["no_master_creation"],
            reason="conflict",
        )


def test_inline_fast_path_skips_arq_enqueue_when_completed_inline(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PHILIXA_TASK_AGENT_INLINE_FAST_PATH", "1")
    fake_task = SimpleNamespace(revision=0, status="queued", state={"messages": ["5 laptop"]})

    class _FakeDB:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, _model, _ident):
            return fake_task

    fake_pool = SimpleNamespace(
        enqueue_job=AsyncMock(),
        aclose=AsyncMock(),
    )

    async def _fake_create_pool(_settings):
        return fake_pool

    async def _fake_execute(_ctx, _ident, _rev=None):
        fake_task.status = "needs_input"

    exec_mock = AsyncMock(side_effect=_fake_execute)
    monkeypatch.setattr(db_session, "AsyncSessionLocal", lambda: _FakeDB())
    monkeypatch.setattr(arq.connections, "create_pool", _fake_create_pool)
    monkeypatch.setattr(task_agent_jobs, "execute_agent_task", exec_mock)

    asyncio.run(task_agent_service.enqueue("t" * 32))

    exec_mock.assert_awaited_once()
    fake_pool.enqueue_job.assert_not_awaited()
    fake_pool.aclose.assert_awaited_once()


def test_master_creation_accepts_explicit_item_units_and_still_rejects_missing_unit(
    monkeypatch: pytest.MonkeyPatch,
):
    now = datetime(2026, 11, 26, 12, 0, 0, tzinfo=timezone.utc)
    row = SimpleNamespace(
        id="d" * 32,
        revision=4,
        organization_id="org-1",
        user_id="usr-1",
        company_id="comp-1",
        action_id=None,
        updated_at=now,
        content={
            "party_name": "Sharma Traders",
            "lines": [{"item_name": "laptop", "quantity": 5, "rate": 35000, "unit": ""}],
        },
    )
    principal = SimpleNamespace(organization_id="org-1", user_id="usr-1", session_id="sess-1")
    company = SimpleNamespace(id="comp-1", name="Philixa Test", identity="ident-1")
    cfg = SimpleNamespace(test_company=True, company="Philixa Test", version=1)
    device = SimpleNamespace(id="dev-1", credential_hash="cred-1")

    unit_el = ET.Element("UNIT", NAME="Nos")
    ledger_el = ET.Element("LEDGER", NAME="Sharma Traders")
    ET.SubElement(ledger_el, "PARENT").text = "Sundry Creditors"
    catalog = {"units": [unit_el], "items": [], "ledgers": [ledger_el]}

    added = []
    events = []

    class _FakePrepDB:
        async def scalar(self, _stmt):
            return "comp-1"

        async def get(self, _model, _key):
            return cfg

        async def scalars(self, _stmt):
            return SimpleNamespace(all=lambda: [])

        def add(self, obj):
            added.append(obj)

        async def flush(self):
            return None

        async def commit(self):
            return None

    async def _scoped_draft(_db, _p, _id, lock=False):
        return row

    async def _noop_async(*_args, **_kwargs):
        return None

    async def _company_for(_db, _p, _cid):
        return company

    async def _bound_device(_db, _c):
        return device

    async def _connector_ready(_d):
        return True

    async def _saved_snapshot(_db, _c):
        return SimpleNamespace(collected_at=now, catalog={})

    monkeypatch.setattr(master_creation_service.drafts, "scoped_draft", _scoped_draft)
    monkeypatch.setattr(master_creation_service.drafts, "editable_action", _noop_async)
    monkeypatch.setattr(master_creation_service.drafts, "company_for", _company_for)
    monkeypatch.setattr(
        master_creation_service.drafts,
        "record_event",
        lambda _db, _row, _uid, kind, data: events.append((kind, data)),
    )
    monkeypatch.setattr(master_creation_service.sync, "bound_device", _bound_device)
    monkeypatch.setattr(master_creation_service.sync, "saved_snapshot", _saved_snapshot)
    monkeypatch.setattr(
        master_creation_service.sync,
        "config_data",
        lambda _cfg: {"test_company": True, "company": "Philixa Test"},
    )
    monkeypatch.setattr(master_creation_service.sync, "now", lambda: now)
    monkeypatch.setattr(master_creation_service, "connector_ready", _connector_ready)
    monkeypatch.setattr(master_creation_service, "deserialize_catalog", lambda _raw: catalog)
    monkeypatch.setattr(purchase_native_context, "fresh", lambda _dt: True)

    db = _FakePrepDB()
    with pytest.raises(HTTPException) as missing_exc:
        asyncio.run(master_creation_service.prepare(db, principal, "d" * 32, create_supplier=False, create_items=True))
    assert missing_exc.value.status_code == 422
    assert "Exact item name and unit required" in missing_exc.value.detail

    result = asyncio.run(
        master_creation_service.prepare(
            db,
            principal,
            "d" * 32,
            create_supplier=False,
            create_items=True,
            item_units={"0": "Nos"},
        )
    )
    assert row.content["lines"][0]["unit"] == "Nos"
    assert row.revision == 5
    assert events == [("master_unit_selected", {"units": {"0": "Nos"}})]
    assert result["preview"]["title"] == "Create missing Tally masters"
    assert result["preview"]["can_confirm"] is True
    assert added[0].payload["masters"][0]["kind"] == "STOCKITEM"
    assert added[0].payload["masters"][0]["name"] == "laptop"
    assert added[0].payload["masters"][0]["fields"]["BASEUNITS"] == "Nos"


def test_inline_fast_path_enqueues_arq_when_inline_times_out_in_running_state(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("PHILIXA_TASK_AGENT_INLINE_FAST_PATH", "1")
    fake_task = SimpleNamespace(revision=0, status="queued", state={"messages": ["5 laptop"]})

    class _FakeDB:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, _model, _ident):
            return fake_task

    fake_pool = SimpleNamespace(
        enqueue_job=AsyncMock(),
        aclose=AsyncMock(),
    )

    async def _fake_create_pool(_settings):
        return fake_pool

    async def _fake_timeout_execute(_ctx, _ident, _rev=None):
        fake_task.status = "running"
        raise asyncio.TimeoutError()

    exec_mock = AsyncMock(side_effect=_fake_timeout_execute)
    monkeypatch.setattr(db_session, "AsyncSessionLocal", lambda: _FakeDB())
    monkeypatch.setattr(arq.connections, "create_pool", _fake_create_pool)
    monkeypatch.setattr(task_agent_jobs, "execute_agent_task", exec_mock)

    asyncio.run(task_agent_service.enqueue("t" * 32))

    exec_mock.assert_awaited_once()
    fake_pool.enqueue_job.assert_awaited_once()
    fake_pool.aclose.assert_awaited_once()


def test_purchase_agent_state_returns_available_units_for_single_and_multi_missing_items(
    monkeypatch: pytest.MonkeyPatch,
):
    assert "name" not in purchase_agent.state.__code__.co_varnames

    now = datetime(2026, 11, 27, 11, 30, 0, tzinfo=timezone.utc)
    principal = SimpleNamespace(
        organization_id="org-1",
        user_id="usr-1",
        role="admin",
        session_id="sess-1",
    )
    company = SimpleNamespace(id="co-1", name="Philixa Test", identity="co-id")

    ledger_el = ET.Element("LEDGER", NAME="Sharma Traders")
    ET.SubElement(ledger_el, "PARENT").text = "Sundry Creditors"
    catalog = {
        "ledgers": [ledger_el],
        "items": [],
        "units": [ET.Element("UNIT", NAME="Nos"), ET.Element("UNIT", NAME="Pcs")],
        "companies": [],
        "non_gst": True,
    }

    current_row = {"row": None}

    class _FakeStateDB:
        async def get(self, _model, _key):
            return None

        async def commit(self):
            return None

    async def _scoped_draft(_db, _p, _id, lock=False):
        return current_row["row"]

    async def _noop_editable(_db, _row, _rev):
        return None

    async def _company_for(_db, _p, _cid):
        return company

    async def _catalog_for(_db, _co):
        return catalog

    async def _reusable_aliases(_db, _p, _cid):
        return {}

    async def _prepare(_db, _p, row):
        return row, catalog, []

    async def _saved_snapshot(_db, _co):
        return SimpleNamespace(generation="gen-1", collected_at=now)

    monkeypatch.setattr(purchase_agent.drafts, "scoped_draft", _scoped_draft)
    monkeypatch.setattr(purchase_agent.drafts, "editable_action", _noop_editable)
    monkeypatch.setattr(purchase_agent.drafts, "company_for", _company_for)
    monkeypatch.setattr(purchase_memory_service, "catalog_for", _catalog_for)
    monkeypatch.setattr(purchase_memory_service, "reusable_aliases", _reusable_aliases)
    monkeypatch.setattr(purchase_conversation, "prepare", _prepare)
    monkeypatch.setattr(purchase_agent.sync, "saved_snapshot", _saved_snapshot)
    monkeypatch.setattr(purchase_agent.native, "fresh", lambda _dt: True)
    monkeypatch.setattr(purchase_checkpoint, "PurchaseSaver", lambda _sf: MemorySaver())
    monkeypatch.setattr(repeat_purchase, "proposal", lambda _c, _ctx: None)

    db = _FakeStateDB()

    row_single = SimpleNamespace(
        id="e" * 32,
        revision=1,
        organization_id="org-1",
        user_id="usr-1",
        company_id="co-1",
        document_id=None,
        action_id=None,
        updated_at=now,
        extraction_metadata={},
        content={
            "party_name": "Sharma Traders",
            "invoice_number": None,
            "lines": [
                {"item_name": "laptop", "quantity": 5, "rate": 35000, "amount": 175000}
            ],
        },
    )
    current_row["row"] = row_single
    res_single = asyncio.run(purchase_agent.state(db, principal, row_single.id))

    assert res_single["draft_id"] == row_single.id
    assert res_single["purchase_assistant"]["available_units"] == ["Nos", "Pcs"]
    assert "Maine Sharma Traders ki purchase details check kar li hain:" in res_single["response"]
    assert "ka bill" not in res_single["response"]
    assert "laptop" in res_single["response"].lower()

    row_multi = SimpleNamespace(
        id="f" * 32,
        revision=1,
        organization_id="org-1",
        user_id="usr-1",
        company_id="co-1",
        document_id=None,
        action_id=None,
        updated_at=now,
        extraction_metadata={},
        content={
            "party_name": "Sharma Traders",
            "invoice_number": None,
            "lines": [
                {"item_name": "laptop", "quantity": 5, "rate": 35000, "amount": 175000},
                {"item_name": "mouse", "quantity": 2, "rate": 500, "amount": 1000},
            ],
        },
    )
    current_row["row"] = row_multi
    res_multi = asyncio.run(purchase_agent.state(db, principal, row_multi.id))

    assert res_multi["purchase_assistant"]["available_units"] == ["Nos", "Pcs"]
    assert "laptop" in res_multi["response"].lower()
    assert "mouse" in res_multi["response"].lower()


def test_gemini_thinking_config_matches_model_generation(monkeypatch: pytest.MonkeyPatch):
    captured_payloads: list[dict] = []

    class _FakeClient:
        async def post(self, url: str, **kwargs):
            captured_payloads.append(kwargs["json"])
            return _FakeResponse(200, _gemini_ok_payload())

    class _FakeClientCM:
        async def __aenter__(self):
            return _FakeClient()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr(ai_engine_manager, "get_settings", lambda: SimpleNamespace(gemini_api_key="test-gemini-key"))
    monkeypatch.setattr(ai_engine_manager, "gemini_client", lambda: _FakeClientCM())
    monkeypatch.setenv("PHILIXA_GEMINI_THINKING_LEVEL", "minimal")

    monkeypatch.setenv("PHILIXA_GEMINI_MODEL", "gemini-3.5-flash-lite")
    monkeypatch.setenv("PHILIXA_GEMINI_FALLBACK_MODEL", "gemini-3.1-flash-lite")
    asyncio.run(call_gemini_json("sys", "user", timeout_seconds=8))
    assert captured_payloads[-1]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "minimal"}

    monkeypatch.setenv("PHILIXA_GEMINI_MODEL", "gemini-2.5-flash")
    asyncio.run(call_gemini_json("sys", "user", timeout_seconds=8))
    assert captured_payloads[-1]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}


def test_gemini_404_retries_fallback_and_fails_over_to_groq(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PHILIXA_GEMINI_MODEL", "gemini-3.5-flash-lite")
    monkeypatch.setenv("PHILIXA_GEMINI_FALLBACK_MODEL", "gemini-3.1-flash-lite")
    called_urls = _patch_gemini_client(
        monkeypatch,
        [_FakeResponse(404), _FakeResponse(200, _gemini_ok_payload())],
    )
    output, usage = asyncio.run(call_gemini_json("sys", "user", timeout_seconds=8))
    assert output == '{"intent": "general_chat"}'
    assert usage["model"] == "gemini-3.1-flash-lite"
    assert len(called_urls) == 2

    # When both Gemini models return 404 or timeout, classify() fails over cleanly to Groq.
    monkeypatch.setattr(intent_router_model, "ready", lambda: True)
    monkeypatch.setattr(ai_engine_manager, "get_active_engine", AsyncMock(return_value="gemini"))
    monkeypatch.setattr(
        intent_router_model,
        "get_settings",
        lambda: SimpleNamespace(ai_api_key="groq-key", groq_api_key="", gemini_api_key="gem-key"),
    )
    monkeypatch.setattr(groq_gateway, "enabled", lambda: True)
    groq_wire = intent_router_model.WireRoute(
        intent="stock_read",
        item_name="*",
        context_relation="standalone",
    ).model_dump_json()
    monkeypatch.setattr(
        intent_router_model,
        "_classify_groq",
        AsyncMock(return_value=(groq_wire, {"usage": {"total_tokens": 50}})),
    )

    for exc in (EngineRequestError("provider_http_error", 404), ai_engine_manager.EngineTimeout({"phase": "response_headers"})):
        monkeypatch.setattr(intent_router_model, "_classify_gemini", AsyncMock(side_effect=exc))
        decision, meta = asyncio.run(intent_router_model.classify("mujhe stock dikhao", {}, "r" * 32))
        assert decision.intent == "stock_read"
        assert decision.item_name == "*"
        assert meta["provider"] == "groq"
        assert meta["failover_from"] == "gemini"


def test_intent_router_maps_date_and_supplier_value_errors_explicitly(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(intent_router_model, "ready", lambda: True)
    monkeypatch.setattr(ai_engine_manager, "get_active_engine", AsyncMock(return_value="gemini"))
    monkeypatch.setattr(
        intent_router_model,
        "get_settings",
        lambda: SimpleNamespace(ai_api_key="", groq_api_key="", gemini_api_key="gem-key"),
    )
    bad_supplier_wire = intent_router_model.WireRoute(
        intent="supplier_query",
        party_name="Hallucinated Traders",
        supplier_question=intent_router_model.SupplierQuestion(data="purchases", quote="kharida"),
        context_relation="standalone",
    ).model_dump_json()
    monkeypatch.setattr(
        intent_router_model,
        "_classify_gemini",
        AsyncMock(return_value=(bad_supplier_wire, {"usage": {"provider": "gemini"}})),
    )
    with pytest.raises(intent_router_model.RoutingOutputError) as exc_info:
        asyncio.run(intent_router_model.classify("kya kharida", {}, "d" * 32))
    assert exc_info.value.diagnostic == [{"field": "evidence", "type": "supplier_query_ungrounded"}]

    bad_date_wire = intent_router_model.WireRoute(
        intent="supplier_query",
        supplier_question=intent_router_model.SupplierQuestion(data="purchases", quote="Pichhle 30 din"),
        time_period=intent_router.TimePeriod(
            kind="explicit_range", from_date="2020-01-01", to_date="2020-01-31", quote="Pichhle 30 din"
        ),
        context_relation="standalone",
    ).model_dump_json()
    monkeypatch.setattr(
        intent_router_model,
        "_classify_gemini",
        AsyncMock(return_value=(bad_date_wire, {"usage": {"provider": "gemini"}})),
    )
    with pytest.raises(intent_router_model.RoutingOutputError) as exc_info2:
        asyncio.run(intent_router_model.classify("Pichhle 30 din me kya purchase hua?", {"today_date": "2026-12-14"}, "e" * 32))
    assert exc_info2.value.diagnostic == [{"field": "evidence", "type": "date_evidence_mismatch"}]

    inverted_range_wire = intent_router_model.WireRoute(
        intent="supplier_query",
        supplier_question=intent_router_model.SupplierQuestion(data="purchases", quote="02-12-2026 se 01-10-2026"),
        time_period=intent_router.TimePeriod(
            kind="explicit_range", from_date="2026-12-02", to_date="2026-10-01", quote="02-12-2026 se 01-10-2026"
        ),
        context_relation="standalone",
    ).model_dump_json()
    monkeypatch.setattr(
        intent_router_model,
        "_classify_gemini",
        AsyncMock(return_value=(inverted_range_wire, {"usage": {"provider": "gemini"}})),
    )
    with pytest.raises(intent_router_model.RoutingOutputError) as exc_info3:
        asyncio.run(intent_router_model.classify("02-12-2026 se 01-10-2026 tak kya purchase hua?", {"today_date": "2026-12-14"}, "f" * 32))
    assert exc_info3.value.diagnostic == [{"field": "evidence", "type": "invalid_report_range"}]


def test_wire_none_list_coercion_and_default_gemini_31(monkeypatch: pytest.MonkeyPatch):
    full_wire = ai_engine_manager.gemini_wire_schema(intent_router_model.routing_schema())
    assert full_wire["required"] == list(full_wire["properties"])
    assert intent_router_model.payload("hi", {})["response_format"]["json_schema"]["strict"] is True

    # Model emitting null for default empty lists / relation must coerce cleanly
    parsed = intent_router_model.WireRoute.model_validate({
        "intent": "analytics_query",
        "context_relation": None,
        "document_fields": None,
        "master_targets": None,
        "restrictions": None,
        "explicit_fields": None,
        "analytics": {
            "op": "query",
            "dataset": "purchase_items",
            "metrics": None,
            "dimensions": ["gst_rate"],
            "parties": None,
            "items": None,
            "clear_filters": None,
            "clear_period": None,
        },
    })
    assert parsed.context_relation == "standalone"
    assert parsed.document_fields == []
    assert parsed.analytics is not None
    assert parsed.analytics.metrics == []
    assert parsed.analytics.parties == []
    assert parsed.analytics.clear_filters is False

    # Verify updated default primary/fallback Gemini models
    monkeypatch.delenv("PHILIXA_GEMINI_MODEL", raising=False)
    monkeypatch.delenv("PHILIXA_GEMINI_FALLBACK_MODEL", raising=False)
    called_urls = _patch_gemini_client(monkeypatch, [_FakeResponse(503), _FakeResponse(200, _gemini_ok_payload())])
    _, usage = asyncio.run(call_gemini_json("sys", "user", timeout_seconds=8))
    assert called_urls[0].endswith("/models/gemini-3.1-flash-lite:generateContent")
    assert called_urls[1].endswith("/models/gemini-3-flash-preview:generateContent")
    assert usage["model"] == "gemini-3-flash-preview"


def test_gemini_timeout_and_500_fall_back_to_next_model(monkeypatch: pytest.MonkeyPatch):
    import httpx as real_httpx

    # 1. ReadTimeout on Attempt #1 falls back cleanly to 2nd model
    monkeypatch.setenv("PHILIXA_GEMINI_MODEL", "gemini-3.1-flash-lite")
    monkeypatch.setenv("PHILIXA_GEMINI_FALLBACK_MODEL", "gemini-3-flash-preview")
    called_urls: list[str] = []
    outcomes: list[object] = [
        real_httpx.ReadTimeout("stalled edge socket"),
        _FakeResponse(200, _gemini_ok_payload()),
    ]

    class _FakeTimeoutClient:
        async def post(self, url: str, **kwargs):
            called_urls.append(url)
            item = outcomes.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    class _FakeCM:
        async def __aenter__(self):
            return _FakeTimeoutClient()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr(ai_engine_manager, "get_settings", lambda: SimpleNamespace(gemini_api_key="test-key"))
    monkeypatch.setattr(ai_engine_manager, "gemini_client", lambda: _FakeCM())
    out, usage = asyncio.run(call_gemini_json("sys", "user", timeout_seconds=12))
    assert out == '{"intent": "general_chat"}'
    assert usage["attempts"] == 2
    assert usage["model"] == "gemini-3-flash-preview"

    # 2. Persistent ReadTimeout across all models raises EngineTimeout
    outcomes.extend([
        real_httpx.ReadTimeout("stalled-1"),
        real_httpx.ReadTimeout("stalled-2"),
    ])
    with pytest.raises(ai_engine_manager.EngineTimeout):
        asyncio.run(call_gemini_json("sys", "user", timeout_seconds=12))

    # 3. Unset fallback env appends gemini-3.1-flash-lite-preview as 3rd model after 503 + 500
    monkeypatch.delenv("PHILIXA_GEMINI_MODEL", raising=False)
    monkeypatch.delenv("PHILIXA_GEMINI_FALLBACK_MODEL", raising=False)
    called_urls.clear()
    outcomes.extend([
        _FakeResponse(503),
        _FakeResponse(500),
        _FakeResponse(200, _gemini_ok_payload()),
    ])
    _, usage3 = asyncio.run(call_gemini_json("sys", "user", timeout_seconds=20))
    assert len(called_urls) == 3
    assert called_urls[0].endswith("/models/gemini-3.1-flash-lite:generateContent")
    assert called_urls[1].endswith("/models/gemini-3-flash-preview:generateContent")
    assert called_urls[2].endswith("/models/gemini-3.1-flash-lite-preview:generateContent")
    assert usage3["attempts"] == 3
    assert usage3["model"] == "gemini-3.1-flash-lite-preview"



