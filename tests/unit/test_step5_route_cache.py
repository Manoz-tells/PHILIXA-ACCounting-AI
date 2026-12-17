"""Step 5 unit tests: tenant-isolated L1 Redis RouteDecision AST cache."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.routing import business_router, intent_router_model, route_cache
from app.services.routing.business_command_service import CommandRequest
from app.services.routing.intent_router import AnalyticsSpec, ReportDate, RouteDecision


class _FakeRedis:
    def __init__(self, *, fail_get: bool = False, fail_set: bool = False):
        self.store: dict[str, tuple[str, int | None]] = {}
        self.fail_get = fail_get
        self.fail_set = fail_set
        self.close_count = 0

    async def get(self, key: str):
        if self.fail_get:
            raise ConnectionError('redis read failed')
        item = self.store.get(key)
        return item[0] if item else None

    async def set(self, key: str, val: str, ex: int | None = None):
        if self.fail_set:
            raise ConnectionError('redis write failed')
        self.store[key] = (val, ex)
        return True

    async def aclose(self):
        self.close_count += 1


class _FakeRouteDB:
    def __init__(self):
        self.rows = []
        self.commits = 0
        self._scalar_calls = 0

    async def execute(self, stmt):
        params = stmt.compile().params
        row = SimpleNamespace(
            id=params['id'],
            organization_id=params.get('organization_id'),
            user_id=params.get('user_id'),
            conversation_id=params.get('conversation_id'),
            request_id=params.get('request_id'),
            input_hash=params['input_hash'],
            status=params.get('status', 'routing'),
            version=params.get('version'),
            context_revision=params.get('context_revision'),
            context_data=params.get('context_data') or {},
            decision=params.get('decision') or {},
            result=params.get('result') or {},
            telemetry=params.get('telemetry') or {},
            created_at=params.get('created_at'),
            updated_at=params.get('updated_at'),
        )
        self.rows.append(row)

    async def scalar(self, stmt):
        self._scalar_calls += 1
        if self._scalar_calls == 1:
            return None
        if self._scalar_calls == 2:
            return self.rows[-1]
        return self.rows[-1].status

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        pass

    async def get(self, model, ident, **kwargs):
        for row in reversed(self.rows):
            if row.id == ident:
                return row
        return None


def _make_request(text: str, **overrides) -> CommandRequest:
    base = {
        'request_id': overrides.pop('request_id', 'req-step5-test-0001'),
        'text': text,
        'client_id': 1,
    }
    base.update(overrides)
    return CommandRequest(**base)


def _base_context(**overrides) -> dict:
    ctx = {
        'company_id': 'comp-1',
        'today_date': '2026-12-16',
        'task_id': None,
        'draft_id': None,
        'attachment_document_ids': [],
        'can_continue': False,
        'last_read': None,
    }
    ctx.update(overrides)
    return ctx


def _analytics_read_decision() -> RouteDecision:
    return RouteDecision(
        intent='analytics_query',
        relation='standalone',
        reported_context_relation='standalone',
        handler='domain_read',
        analytics=AnalyticsSpec(
            op='query',
            dataset='purchase_items',
            metrics=['total_spend'],
            dimensions=['gst_rate'],
        ),
        reason='gst_breakup',
    )


def test_route_cache_hit_miss_and_normalization(monkeypatch):
    monkeypatch.setenv('PHILIXA_ROUTE_CACHE_ENABLED', '1')
    fake_redis = _FakeRedis()
    monkeypatch.setattr(route_cache, 'get_redis_client', AsyncMock(return_value=fake_redis))

    decision = _analytics_read_decision()
    ctx = _base_context()
    req1 = _make_request('GST rate wise purchase breakup dikhao')
    assert asyncio.run(route_cache.get_cached_route('org-1', req1, ctx)) is None

    stored = asyncio.run(route_cache.store_cached_route('org-1', req1, ctx, decision))
    assert stored is True
    assert len(fake_redis.store) == 1
    ttl = next(iter(fake_redis.store.values()))[1]
    assert ttl == 900

    req_norm = _make_request('  gst   rate WISE purchase breakup dikhao  ')
    hit = asyncio.run(route_cache.get_cached_route('org-1', req_norm, ctx))
    assert hit is not None
    assert hit.intent == 'analytics_query'
    assert hit.analytics is not None
    assert hit.analytics.dimensions == ['gst_rate']
    assert fake_redis.close_count >= 3


def test_route_cache_tenant_company_and_date_isolation(monkeypatch):
    monkeypatch.setenv('PHILIXA_ROUTE_CACHE_ENABLED', '1')
    fake_redis = _FakeRedis()
    monkeypatch.setattr(route_cache, 'get_redis_client', AsyncMock(return_value=fake_redis))

    decision = RouteDecision(
        intent='report_read',
        relation='standalone',
        reported_context_relation='standalone',
        handler='domain_read',
        report='get_profit_and_loss',
        report_dates=[ReportDate(field='from_date', value='2026-12-01', quote='is mahine')],
        reason='pnl_read',
    )
    req = _make_request('Is mahine ka Profit and Loss dikhao')
    ctx_a = _base_context(company_id='comp-A', today_date='2026-12-16')

    assert asyncio.run(route_cache.store_cached_route('org-A', req, ctx_a, decision)) is True
    assert asyncio.run(route_cache.get_cached_route('org-A', req, ctx_a)) is not None

    # Cross-tenant isolation
    assert asyncio.run(route_cache.get_cached_route('org-B', req, ctx_a)) is None
    # Cross-company isolation
    assert asyncio.run(route_cache.get_cached_route('org-A', req, _base_context(company_id='comp-B', today_date='2026-12-16'))) is None
    # Day rollover isolation
    assert asyncio.run(route_cache.get_cached_route('org-A', req, _base_context(company_id='comp-A', today_date='2026-12-17'))) is None


def test_route_cache_rejects_patches_mutations_and_active_context(monkeypatch):
    monkeypatch.setenv('PHILIXA_ROUTE_CACHE_ENABLED', '1')
    fake_redis = _FakeRedis()
    monkeypatch.setattr(route_cache, 'get_redis_client', AsyncMock(return_value=fake_redis))
    ctx = _base_context()

    # 1. Analytics follow-up patch must NEVER cache
    patch_decision = RouteDecision(
        intent='analytics_query',
        relation='standalone',
        reported_context_relation='continue_current',
        handler='domain_read',
        analytics=AnalyticsSpec(op='patch', dataset='purchase_items'),
        reason='followup_patch',
    )
    assert asyncio.run(route_cache.store_cached_route('org-1', _make_request('Aur pichhle mahine?'), ctx, patch_decision)) is False

    # Even if a model tagged patch as standalone, op == 'patch' is rejected
    sneaky_patch = patch_decision.model_copy(update={'reported_context_relation': 'standalone'})
    assert asyncio.run(route_cache.store_cached_route('org-1', _make_request('Aur pichhle mahine?'), ctx, sneaky_patch)) is False

    # 2. Mutating / non-read handlers must NEVER cache
    purchase_decision = RouteDecision(
        intent='purchase',
        relation='standalone',
        reported_context_relation='standalone',
        handler='agent',
        reason='purchase_entry',
    )
    assert asyncio.run(route_cache.store_cached_route('org-1', _make_request('Cement kharida'), ctx, purchase_decision)) is False

    # 3. Context-borrowed entity when last_read is populated must NOT cache
    prior_ctx = _base_context(last_read={'item_name': 'Cement', 'party_name': 'Sharma Traders'})
    borrowed_decision = RouteDecision(
        intent='stock_read',
        relation='standalone',
        reported_context_relation='standalone',
        handler='domain_read',
        item_name='Cement',
        reason='borrowed_item',
    )
    assert asyncio.run(route_cache.store_cached_route('org-1', _make_request('Iska closing stock batao'), prior_ctx, borrowed_decision)) is False

    # Self-contained query with last_read populated DOES cache safely
    self_contained = RouteDecision(
        intent='stock_read',
        relation='standalone',
        reported_context_relation='standalone',
        handler='domain_read',
        item_name='Cement',
        reason='explicit_item',
    )
    assert asyncio.run(route_cache.store_cached_route('org-1', _make_request('Abhi Cement kitna pada hai?'), prior_ctx, self_contained)) is True

    # SPA metadata purchase_context alone must NOT block L1 lookup/store
    spa_req = _make_request('Abhi Cement kitna pada hai?', fields={'purchase_context': 'c' * 32})
    assert route_cache.is_lookup_eligible(spa_req, ctx) is True
    assert route_cache.is_store_eligible(self_contained, spa_req, ctx) is True

    # New topic switched mid-chat (reported_context_relation='switch_topic') IS standalone & cacheable
    switch_req = _make_request('Is mahine ka Profit and Loss dikhao')
    switch_decision = RouteDecision(
        intent='report_read',
        relation='standalone',
        reported_context_relation='switch_topic',
        handler='domain_read',
        report='get_profit_and_loss',
        report_dates=[ReportDate(field='from_date', value='2026-12-01', quote='Is mahine')],
        reason='switch_topic_pnl',
    )
    assert asyncio.run(route_cache.store_cached_route('org-1', switch_req, ctx, switch_decision)) is True
    replayed = asyncio.run(route_cache.get_cached_route('org-1', switch_req, ctx))
    assert replayed is not None
    assert replayed.relation == 'standalone'
    assert replayed.reported_context_relation == 'standalone'

    # Standalone op='query' with clear_filters/clear_period=True DOES cache safely
    clear_query = _analytics_read_decision().model_copy(
        update={
            'analytics': AnalyticsSpec(
                op='query',
                dataset='purchase_items',
                metrics=['total_amount', 'net_tax_amount'],
                dimensions=['gst_rate'],
                clear_filters=True,
                clear_period=True,
            )
        }
    )
    assert asyncio.run(route_cache.store_cached_route('org-1', _make_request('GST rate wise purchase breakup dikhao'), prior_ctx, clear_query)) is True

    # While 'unclear' reported_context_relation remains rejected
    unclear_decision = switch_decision.model_copy(update={'reported_context_relation': 'unclear'})
    assert route_cache.is_store_eligible(unclear_decision, switch_req, ctx) is False

    # Explicit action/form fields MUST still block L1 lookup
    assert route_cache.is_lookup_eligible(_make_request('Abhi Cement kitna pada hai?', fields={'item_name': 'Cement'}), ctx) is False
    assert route_cache.is_lookup_eligible(_make_request('Abhi Cement kitna pada hai?', fields={'purchase_tax_review': True}), ctx) is False

    # 4. Lookup blockers (active task/draft/attachments/retry/refresh/selection)
    assert route_cache.is_lookup_eligible(_make_request('Abhi Cement kitna pada hai?', context_refresh=True), ctx) is False
    assert route_cache.is_lookup_eligible(_make_request('Abhi Cement kitna pada hai?', routing_retry_of='a' * 32), ctx) is False
    assert route_cache.is_lookup_eligible(_make_request('Abhi Cement kitna pada hai?', intent='stock_read'), ctx) is False
    assert route_cache.is_lookup_eligible(_make_request('Abhi Cement kitna pada hai?'), _base_context(task_id='t1')) is False
    assert route_cache.is_lookup_eligible(_make_request('Abhi Cement kitna pada hai?'), _base_context(draft_id='d1')) is False
    assert route_cache.is_lookup_eligible(_make_request('Abhi Cement kitna pada hai?'), _base_context(can_continue=True)) is False
    assert route_cache.is_lookup_eligible(_make_request('Abhi Cement kitna pada hai?'), _base_context(attachment_document_ids=['doc1'])) is False


def test_route_cache_fail_open_on_redis_or_corrupt_data(monkeypatch):
    monkeypatch.setenv('PHILIXA_ROUTE_CACHE_ENABLED', '1')
    failing_redis = _FakeRedis(fail_get=True, fail_set=True)
    monkeypatch.setattr(route_cache, 'get_redis_client', AsyncMock(return_value=failing_redis))

    req = _make_request('GST rate wise purchase breakup dikhao')
    ctx = _base_context()
    assert asyncio.run(route_cache.store_cached_route('org-1', req, ctx, _analytics_read_decision())) is False
    assert asyncio.run(route_cache.get_cached_route('org-1', req, ctx)) is None

    # Corrupt JSON or spoofed mutating payload injected into Redis -> ignored cleanly
    bad_redis = _FakeRedis()
    key = route_cache._cache_key('org-1', req.text, ctx)
    bad_redis.store[key] = ('{"intent":"purchase","relation":"standalone","handler":"agent"}', 900)
    monkeypatch.setattr(route_cache, 'get_redis_client', AsyncMock(return_value=bad_redis))
    assert asyncio.run(route_cache.get_cached_route('org-1', req, ctx)) is None


def test_business_router_route_uses_route_cache_on_repeat_read(monkeypatch):
    monkeypatch.setenv('PHILIXA_ROUTE_CACHE_ENABLED', '1')
    monkeypatch.setenv('PHILIXA_INTENT_ROUTER', '1')
    monkeypatch.setenv('PHILIXA_INTENT_ROUTER_MODEL_AVAILABLE', '1')

    fake_redis = _FakeRedis()
    monkeypatch.setattr(route_cache, 'get_redis_client', AsyncMock(return_value=fake_redis))

    from app.ai import engine_manager

    monkeypatch.setattr(engine_manager, 'get_active_engine', AsyncMock(return_value='gemini'))
    monkeypatch.setattr(business_router, 'context_for', AsyncMock(side_effect=[
        _base_context(),
        _base_context(last_read={'semantic_query': {'dataset': 'purchase_items', 'dimensions': ['gst_rate']}}),
        _base_context(last_read={'semantic_query': {'dataset': 'purchase_items', 'dimensions': ['gst_rate']}}),
        _base_context(),
    ]))
    monkeypatch.setattr(business_router, 'assert_fresh', AsyncMock())
    monkeypatch.setattr(business_router, 'dispatch', AsyncMock(return_value={'status': 'completed', 'message': 'ok'}))
    monkeypatch.setattr(business_router, 'fast_route', lambda *a, **kw: None)

    reserve_calls = []

    async def fake_reserve(db, row):
        reserve_calls.append(row.id)
        row.status = 'classifying'
        row.telemetry = {**row.telemetry, 'model_attempts': int(row.telemetry.get('model_attempts') or 0) + 1}

    monkeypatch.setattr(business_router, 'reserve_model', fake_reserve)

    classify_mock = AsyncMock(side_effect=[
        (_analytics_read_decision(), {'provider': 'gemini'}),
        (
            RouteDecision(
                intent='analytics_query',
                relation='standalone',
                reported_context_relation='continue_current',
                handler='domain_read',
                analytics=AnalyticsSpec(op='patch', dataset='purchase_items'),
                reason='patch_prev_month',
            ),
            {'provider': 'gemini'},
        ),
        (_analytics_read_decision(), {'provider': 'gemini'}),
    ])
    monkeypatch.setattr(intent_router_model, 'classify', classify_mock)

    principal = SimpleNamespace(organization_id='org-1', user_id='user-1', role='owner')

    # Turn 1: cold miss -> calls reserve_model + classify, stores AST in L1 cache
    db1 = _FakeRouteDB()
    res1 = asyncio.run(business_router.route(db1, principal, _make_request('GST rate wise purchase breakup dikhao', request_id='req-step5-turn-0001')))
    assert res1['status'] == 'completed'
    assert classify_mock.await_count == 1
    assert len(reserve_calls) == 1
    assert db1.rows[-1].telemetry['path'] == 'model'

    # Turn 2: follow-up patch -> misses L1 cache, calls classify, NEVER stored in L1 cache
    db2 = _FakeRouteDB()
    res2 = asyncio.run(business_router.route(db2, principal, _make_request('Aur pichhle mahine?', request_id='req-step5-turn-0002')))
    assert res2['status'] == 'completed'
    assert classify_mock.await_count == 2
    assert len(reserve_calls) == 2

    # Turn 3: exact repeat -> hits L1 Route Cache, skips reserve_model & classify completely!
    db3 = _FakeRouteDB()
    res3 = asyncio.run(business_router.route(db3, principal, _make_request('  gst rate wise purchase breakup dikhao ', request_id='req-step5-turn-0003')))
    assert res3['status'] == 'completed'
    assert classify_mock.await_count == 2
    assert len(reserve_calls) == 2
    assert db3.rows[-1].telemetry['path'] == 'route_cache'
    assert db3.rows[-1].telemetry['route_cache_hit'] is True
    assert db3.rows[-1].telemetry['model_attempts'] == 0

    # Turn 4: explicit routing_retry_of bypasses L1 cache -> calls classify
    db4 = _FakeRouteDB()
    res4 = asyncio.run(business_router.route(db4, principal, _make_request('GST rate wise purchase breakup dikhao', request_id='req-step5-turn-0004', routing_retry_of='b' * 32)))
    assert res4['status'] == 'completed'
    assert classify_mock.await_count == 3
    assert len(reserve_calls) == 3


def test_business_router_releases_pre_dispatch_lock_on_cancelled_error(monkeypatch):
    monkeypatch.setenv('PHILIXA_ROUTE_CACHE_ENABLED', '0')
    monkeypatch.setenv('PHILIXA_INTENT_ROUTER', '1')
    monkeypatch.setenv('PHILIXA_INTENT_ROUTER_MODEL_AVAILABLE', '1')

    from app.ai import engine_manager

    monkeypatch.setattr(engine_manager, 'get_active_engine', AsyncMock(return_value='gemini'))
    monkeypatch.setattr(business_router, 'context_for', AsyncMock(return_value=_base_context()))
    monkeypatch.setattr(business_router, 'fast_route', lambda *a, **kw: None)

    async def fake_reserve(db, row):
        row.status = 'classifying'
        row.telemetry = {**row.telemetry, 'model_attempts': 1}

    monkeypatch.setattr(business_router, 'reserve_model', fake_reserve)
    monkeypatch.setattr(intent_router_model, 'classify', AsyncMock(side_effect=asyncio.CancelledError()))

    principal = SimpleNamespace(organization_id='org-1', user_id='user-1', role='owner')
    db = _FakeRouteDB()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(business_router.route(db, principal, _make_request('Abhi Cement kitna pada hai?', request_id='req-cancel-test-0001')))

    assert len(db.rows) == 1
    row = db.rows[0]
    assert row.status == 'failed'
    assert row.result['can_retry_routing'] is True
    assert row.telemetry['failure_type'] == 'CancelledError'
    assert row.result['issues'][0]['code'] == 'routing_cancelled'
    assert db.commits >= 2
