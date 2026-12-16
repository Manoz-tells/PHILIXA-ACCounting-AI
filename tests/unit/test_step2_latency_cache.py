"""Step 2 unit tests: lock-free O(1) reserve_model and AlterID-keyed MCP report cache."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import inspect
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from app.ai.groq_gateway import QuotaDeferred
from app.models.organization import Organization
from app.models.organization_membership import OrganizationMembership
from app.models.tally import TallyDevice
from app.models.tally_warehouse import TallySyncWatermark
from app.models.user import User
from app.services.routing import business_router
from app.services.routing.business_command_service import ParsedCommand
from app.services.tally import tally_mcp, tally_mcp_service


class _FakeRedis:
    def __init__(self):
        self.store: dict[str, tuple[str, int | None]] = {}
        self.closed = False

    async def get(self, key: str):
        item = self.store.get(key)
        return item[0].encode('utf-8') if item else None

    async def set(self, key: str, val: str, ex: int | None = None):
        self.store[key] = (val, ex)
        return True

    async def aclose(self):
        self.closed = True


class _FakeAggResult:
    def __init__(self, values):
        self._values = list(values)

    def all(self):
        return list(self._values)


class _FakeReserveDB:
    def __init__(self, *, run_states, route_telemetries):
        self.run_states = run_states
        self.route_telemetries = route_telemetries
        self._call = 0
        self.committed = False
        self.executed_sql: list[str] = []

    def get_bind(self):
        return SimpleNamespace(dialect=SimpleNamespace(name='sqlite'))

    async def scalars(self, stmt):
        self._call += 1
        return _FakeAggResult(self.run_states if self._call == 1 else self.route_telemetries)

    async def execute(self, stmt, params=None):
        self.executed_sql.append(str(stmt))
        raise AssertionError('Unexpected raw execute on sqlite dialect')

    async def commit(self):
        self.committed = True


def test_reserve_model_has_no_advisory_lock_and_enforces_caps(monkeypatch):
    src = inspect.getsource(business_router.reserve_model)
    assert 'pg_advisory_xact_lock' not in src

    from app.ai import engine_manager, groq_gateway
    from app.jobs import task_agent_jobs

    monkeypatch.setattr(engine_manager, 'get_active_engine', AsyncMock(return_value='gemini'))
    monkeypatch.setattr(groq_gateway, 'free_call_limit', lambda: 2)
    monkeypatch.setattr(task_agent_jobs, 'billing_limits', lambda: ('paid', Decimal('0.10'), Decimal('0.02')))

    # Under paid cap -> reserves cleanly
    row = SimpleNamespace(telemetry={'note': 'x'}, status='routing')
    db_ok = _FakeReserveDB(
        run_states=[{'reserved_usd': '0.02'}],
        route_telemetries=[{'reserved_usd': '0.04'}],
    )
    asyncio.run(business_router.reserve_model(db_ok, row))
    assert row.status == 'classifying'
    assert row.telemetry['reserved_usd'] == '0.02'
    assert db_ok.committed is True

    # Over paid cap -> QuotaDeferred('local_cap')
    db_over = _FakeReserveDB(
        run_states=[{'reserved_usd': '0.05'}],
        route_telemetries=[{'reserved_usd': '0.04'}],
    )
    with pytest.raises(QuotaDeferred) as exc_paid:
        asyncio.run(business_router.reserve_model(db_over, SimpleNamespace(telemetry={}, status='routing')))
    assert exc_paid.value.reason == 'local_cap'

    # Free tier limit reached for groq -> QuotaDeferred('local_cap')
    monkeypatch.setattr(engine_manager, 'get_active_engine', AsyncMock(return_value='groq'))
    monkeypatch.setattr(task_agent_jobs, 'billing_limits', lambda: ('free', Decimal('0'), Decimal('0')))
    db_free_full = _FakeReserveDB(
        run_states=[{'free_call': True, 'provider': 'groq'}],
        route_telemetries=[{'free_call': True, 'provider': 'groq'}],
    )
    with pytest.raises(QuotaDeferred) as exc_free:
        asyncio.run(business_router.reserve_model(db_free_full, SimpleNamespace(telemetry={}, status='routing')))
    assert exc_free.value.reason == 'local_cap'


def test_mcp_report_alter_id_cache_hit_invalidation_and_auth(monkeypatch):
    monkeypatch.setenv('PHILIXA_MCP_READ_ENABLED', '1')
    monkeypatch.setenv('PHILIXA_MCP_CACHE_ENABLED', '1')
    monkeypatch.setenv('PHILIXA_MCP_CACHE_TTL_SECONDS', '300')

    fake_redis = _FakeRedis()
    monkeypatch.setattr(tally_mcp_service, 'get_redis_client', AsyncMock(return_value=fake_redis))

    comp_id = 'a' * 32
    principal = SimpleNamespace(organization_id='org1', user_id='u1', role='owner')
    company = SimpleNamespace(id=comp_id, name='Philixa Test', identity='guid-comp-1', device_id='dev1')
    device = SimpleNamespace(id='dev1', organization_id='org1', revoked=False, credential_hash='cred-hash-1')
    membership = SimpleNamespace(status='active', role='owner')
    user = SimpleNamespace(id='u1', is_active=True)
    org = SimpleNamespace(id='org1', is_active=True)
    watermark = SimpleNamespace(
        company_id=comp_id,
        organization_id='org1',
        last_master_alter_id=263,
        last_voucher_alter_id=38,
        last_synced_at=datetime(2026, 12, 16, tzinfo=timezone.utc),
    )

    class _FakeMCPDB:
        async def get(self, model, ident, **kwargs):
            if model is TallyDevice:
                return device if ident == 'dev1' else None
            if model is TallySyncWatermark:
                return watermark
            if model is OrganizationMembership:
                return membership
            if model is User:
                return user
            if model is Organization:
                return org
            return None

        async def refresh(self, obj):
            return None

    monkeypatch.setattr(tally_mcp_service, 'resolve_scope', AsyncMock(return_value=[company]))

    live_payload = {
        'company': 'Philixa Test',
        'identity': 'guid-comp-1',
        'tool': 'get_profit_and_loss',
        'commit': tally_mcp.PIN,
        'backend': 'mcp',
        'result': {
            'content': [{
                'type': 'text',
                'text': json.dumps({
                    'ENVELOPE': {
                        'PLNAME': [{'DSPACCNAME': {'DSPDISPNAME': 'Purchases'}}],
                        'PLAMT': [{'PLMAINAMT': '-349865.00'}],
                    }
                }),
            }]
        },
    }
    req_job = AsyncMock(return_value=live_payload)
    monkeypatch.setattr(tally_mcp_service, 'request_job', req_job)

    parsed = ParsedCommand(
        intent='mcp_read',
        company_id=comp_id,
        mcp_tool='get_profit_and_loss',
        mcp_arguments={'from': '2026-12-01', 'to': '2026-12-16'},
    )
    db = _FakeMCPDB()

    # 1. Cache miss -> live Tally call -> stored in Redis keyed with AlterID 263:38
    r1 = asyncio.run(tally_mcp_service.read_report(db, principal, parsed))
    assert r1['capability'] == 'read_result'
    assert r1.get('cache_hit') is None
    assert req_job.await_count == 1
    assert len(fake_redis.store) == 1
    first_key = next(iter(fake_redis.store))
    assert ':263:38' in first_key

    # 2. Same AlterID -> hits Redis cache cleanly without calling request_job
    r2 = asyncio.run(tally_mcp_service.read_report(db, principal, parsed))
    assert r2['capability'] == 'read_result'
    assert r2['cache_hit'] is True
    assert r2['mcp_report']['rows'] == [['Purchases', '-349865.00']]
    assert req_job.await_count == 1

    # 3. Voucher AlterID bumps 38 -> 39 -> cache misses automatically and fetches fresh
    watermark.last_voucher_alter_id = 39
    r3 = asyncio.run(tally_mcp_service.read_report(db, principal, parsed))
    assert r3['capability'] == 'read_result'
    assert r3.get('cache_hit') is None
    assert req_job.await_count == 2
    assert len(fake_redis.store) == 2

    # 4. Missing watermark sync -> bypasses cache cleanly
    watermark.last_synced_at = None
    r4 = asyncio.run(tally_mcp_service.read_report(db, principal, parsed))
    assert r4['capability'] == 'read_result'
    assert r4.get('cache_hit') is None
    assert req_job.await_count == 3

    # 5. Revoked membership STILL blocks even on a warm AlterID cache hit
    watermark.last_synced_at = datetime(2026, 12, 16, tzinfo=timezone.utc)
    membership.status = 'suspended'
    with pytest.raises(HTTPException) as exc_auth:
        asyncio.run(tally_mcp_service.read_report(db, principal, parsed))
    assert exc_auth.value.status_code == 403
