"""Step 4 unit tests: zero-sleep BLPOP tally bridge, bundle verify cache, and warm MCP pool."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api.v1 import routes_tally_bridge
from app.services.tally import tally_connector, tally_mcp
from app.services.tally.tally_connector import TallyError
from helper import mcp_runtime


class _FakePipe:
    def __init__(self, ops: list):
        self.ops = ops
        self.batch: list[tuple[str, str, int | None]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def set(self, k: str, v: str, ex: int | None = None):
        self.batch.append((k, v, ex))

    async def execute(self):
        self.ops.append(('pipeline_execute', len(self.batch), list(self.batch)))
        return [True] * len(self.batch)


class _FakeBridgeRedis:
    def __init__(self, *, online: bool, blpop_result=None, job_exists: bool = True):
        self.online = online
        self.blpop_result = blpop_result
        self.job_exists = job_exists
        self.ops: list = []
        self.closed = False

    async def exists(self, key: str):
        self.ops.append(('exists', key))
        if key.startswith('tally:online:'):
            return 1 if self.online else 0
        if key.startswith('tally:job:'):
            return 1 if self.job_exists else 0
        return 0

    def pipeline(self, transaction: bool = False):
        return _FakePipe(self.ops)

    async def blpop(self, keys, timeout=0):
        self.ops.append(('blpop', list(keys), timeout))
        return self.blpop_result

    async def lpop(self, key):
        self.ops.append(('lpop', key))
        return None

    async def aclose(self):
        self.closed = True


class _FakeScalars:
    def __init__(self, items):
        self._items = items

    def all(self):
        return list(self._items)


class _FakeBridgeDB:
    def __init__(self, ops: list, companies):
        self.ops = ops
        self.companies = companies
        self.commit_count = 0

    async def scalars(self, stmt):
        return _FakeScalars(self.companies)

    async def scalar(self, stmt):
        return 'comp-1'

    async def commit(self):
        self.commit_count += 1
        self.ops.append(('db_commit', self.commit_count))


def test_bridge_jobs_uses_pipeline_releases_db_before_blpop_and_keeps_priority(monkeypatch):
    monkeypatch.setenv('PHILIXA_BRIDGE_LONGPOLL_SECONDS', '10')
    device = SimpleNamespace(id='dev1', organization_id='org1', credential_hash='cred1')
    company = SimpleNamespace(id='comp-1', identity='guid-1', name='Philixa Test')

    # Warm poll: single pipeline + db.commit() BEFORE redis.blpop(...)
    job_payload = {
        'id': 'a' * 32,
        'operation': 'stock',
        'credential_version': 'cred1',
        'identity': 'guid-1',
        'company': 'Philixa Test',
    }
    shared_ops: list = []
    redis_warm = _FakeBridgeRedis(online=True, blpop_result=(b'tally:queue:dev1', json.dumps(job_payload).encode()))
    redis_warm.ops = shared_ops
    db_warm = _FakeBridgeDB(shared_ops, [company])
    monkeypatch.setattr(routes_tally_bridge, 'get_redis_client', AsyncMock(return_value=redis_warm))

    res = asyncio.run(routes_tally_bridge.jobs(protocol_version=13, device=device, db=db_warm))
    assert res['job']['id'] == 'a' * 32
    assert 'credential_version' not in res['job']
    assert redis_warm.closed is True

    pipe_items = [op for op in shared_ops if op[0] == 'pipeline_execute']
    assert len(pipe_items) == 1
    assert pipe_items[0][1] == 14  # online + protocol + v2..v13online

    commit_idx = next(i for i, op in enumerate(shared_ops) if op[0] == 'db_commit')
    blpop_idx = next(i for i, op in enumerate(shared_ops) if op[0] == 'blpop')
    assert commit_idx < blpop_idx
    blpop_keys, blpop_timeout = shared_ops[blpop_idx][1], shared_ops[blpop_idx][2]
    assert blpop_timeout == 10
    assert blpop_keys[0] == 'tally:queue:v9:dev1'
    assert blpop_keys[-1] == 'tally:queue:dev1'
    assert blpop_keys.index('tally:queue:v9:dev1') < blpop_keys.index('tally:queue:v2:dev1') < blpop_keys.index('tally:queue:v13:dev1')

    # Cold initial connect (not online): returns immediately (no blpop wait)
    cold_ops: list = []
    redis_cold = _FakeBridgeRedis(online=False)
    redis_cold.ops = cold_ops
    db_cold = _FakeBridgeDB(cold_ops, [company])
    monkeypatch.setattr(routes_tally_bridge, 'get_redis_client', AsyncMock(return_value=redis_cold))
    res_cold = asyncio.run(routes_tally_bridge.jobs(protocol_version=13, device=device, db=db_cold))
    assert res_cold['job'] is None
    assert not any(op[0] == 'blpop' for op in cold_ops)


def test_warm_mcp_pool_reuses_client_caches_bundle_hash_and_evicts_on_switch_or_error(tmp_path, monkeypatch):
    mcp_runtime._VERIFIED_BUNDLES.clear()
    mcp_runtime._DISCOVER_CACHE.clear()
    mcp_runtime.close_warm_pool()

    bundle_dir = tmp_path / 'mcp_bundle'
    (bundle_dir / 'dist').mkdir(parents=True)
    js_file = bundle_dir / 'dist' / 'philixa.js'
    js_bytes = b'// synthetic bundle\n'
    js_file.write_bytes(js_bytes)
    manifest = {
        'commit': tally_mcp.PIN,
        'runtimeFiles': {'dist/philixa.js': hashlib.sha256(js_bytes).hexdigest()},
    }
    (bundle_dir / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')

    created_clients: list = []
    closed_clients: list = []
    should_fail = {'flag': False}

    class _FakeGateway:
        def __init__(self, company, port):
            self.company = company
            self.port = port
            self.url = f'http://127.0.0.1:{port}/tok'
            self.exited = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.exited = True

    class _FakeStdioClient:
        def __init__(self, bundle, gateway_url, node=None):
            mcp_runtime._verify_bundle_once(Path(bundle))
            self.pid = 1000 + len(created_clients)
            self.process = SimpleNamespace(poll=lambda: None)
            self.calls = 0
            created_clients.append(self)

        def call(self, tool, arguments):
            self.calls += 1
            if should_fail['flag']:
                raise TallyError('Pipe broken')
            return {'content': [{'type': 'text', 'text': json.dumps([{'pid': self.pid, 'tool': tool}])}]}

        def close(self):
            closed_clients.append(self.pid)

    monkeypatch.setattr(mcp_runtime, 'ReadGateway', _FakeGateway)
    monkeypatch.setattr(mcp_runtime, 'StdioClient', _FakeStdioClient)
    monkeypatch.setattr(
        tally_connector,
        'local_operation',
        AsyncMock(return_value={
            'companies': [
                {'name': 'Philixa Test', 'identity': 'id-1'},
                {'name': 'Other Co', 'identity': 'id-2'},
            ]
        }),
    )

    # 1. Verify bundle hash cache prevents redundant SHA-256 work on repeat calls
    hash_calls = 0
    orig_sha = mcp_runtime.hashlib.sha256

    def _counting_sha(data=b''):
        nonlocal hash_calls
        hash_calls += 1
        return orig_sha(data)

    monkeypatch.setattr(mcp_runtime.hashlib, 'sha256', _counting_sha)
    r1 = mcp_runtime.execute_read(bundle_dir, 9000, 'Philixa Test', 'id-1', 'get_profit_and_loss', {'from': '01-12-2026', 'to': '16-12-2026'})
    r2 = mcp_runtime.execute_read(bundle_dir, 9000, 'Philixa Test', 'id-1', 'get_balance_sheet', {'asOf': '16-12-2026'})
    assert hash_calls == 1
    assert len(created_clients) == 1
    assert created_clients[0].calls == 2
    assert r1['result']['content'][0]['text'].find('"pid": 1000') != -1
    assert r2['result']['content'][0]['text'].find('"pid": 1000') != -1

    # 2. Switching company closes old child (pid 1000) and spawns isolated new one (pid 1001)
    r3 = mcp_runtime.execute_read(bundle_dir, 9000, 'Other Co', 'id-2', 'get_ledgers', {})
    assert len(created_clients) == 2
    assert closed_clients == [1000]
    assert '1001' in r3['result']['content'][0]['text']

    # 3. Error inside call() closes and evicts the pooled client (pid 1001)
    should_fail['flag'] = True
    with pytest.raises(TallyError):
        mcp_runtime.execute_read(bundle_dir, 9000, 'Other Co', 'id-2', 'get_ledgers', {})
    assert closed_clients == [1000, 1001]

    mcp_runtime.close_warm_pool()
