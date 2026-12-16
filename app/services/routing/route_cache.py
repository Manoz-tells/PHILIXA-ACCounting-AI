"""Tenant-isolated L1 Redis cache for read-only RouteDecision ASTs.

Caches ONLY validated, standalone, read-only routing specifications (never financial
numbers, write/mutating intents, active tasks/drafts, or context-dependent follow-ups).
"""

from __future__ import annotations

import hashlib
import logging
import os
from datetime import date
from typing import Any

from app.core.redis import get_redis_client
from app.services.routing.intent_router import RouteDecision, VERSION, validate_evidence

logger = logging.getLogger(__name__)

CACHEABLE_READ_INTENTS: frozenset[str] = frozenset({
    'analytics_query',
    'report_read',
    'stock_read',
    'supplier_read',
    'purchase_history_read',
})

MAX_CACHEABLE_QUERY_CHARS = 500
DEFAULT_TTL_SECONDS = 900

# UI metadata keys sent by business-chat.js on ordinary queries that do not
# alter standalone read semantics (tenant/company isolation uses context['company_id']).
NON_BLOCKING_FIELD_KEYS: frozenset[str] = frozenset({'purchase_context'})


def cache_enabled() -> bool:
    """Return whether L1 route caching is enabled for the current process."""
    default = '0' if os.getenv('PYTEST_CURRENT_TEST') else '1'
    return os.getenv('PHILIXA_ROUTE_CACHE_ENABLED', default).strip().lower() in (
        '1',
        'true',
        'yes',
        'on',
    )


def _ttl_seconds() -> int:
    raw = os.getenv('PHILIXA_ROUTE_CACHE_TTL_SECONDS', str(DEFAULT_TTL_SECONDS))
    try:
        ttl = int(raw)
    except ValueError:
        return DEFAULT_TTL_SECONDS
    return max(60, min(ttl, 86400))


def normalize_query_text(text: str | None) -> str:
    """Normalize whitespace and casing while preserving exact tokens and numbers."""
    return ' '.join((text or '').strip().lower().split())


def _isolated_today(context: dict[str, Any]) -> str:
    raw_today = context.get('today_date')
    if raw_today:
        return str(raw_today)
    return date.today().isoformat()


def _cache_key(
    organization_id: Any,
    text: str,
    context: dict[str, Any],
) -> str:
    company_id = str(context.get('company_id') or 'none')
    today_date = _isolated_today(context)
    normalized = normalize_query_text(text)
    query_sha = hashlib.sha256(normalized.encode('utf-8')).hexdigest()
    return f'philixa:route_cache:{VERSION}:{organization_id}:{company_id}:{today_date}:{query_sha}'


def _has_explicit_fields(fields: Any) -> bool:
    if not fields:
        return False
    if hasattr(fields, 'model_dump'):
        defaults = type(fields)().model_dump()
        return any(
            k not in NON_BLOCKING_FIELD_KEYS and v != defaults.get(k)
            for k, v in fields.model_dump().items()
        )
    if isinstance(fields, dict):
        return any(
            k not in NON_BLOCKING_FIELD_KEYS and bool(v)
            for k, v in fields.items()
        )
    return True


def is_lookup_eligible(request: Any, context: dict[str, Any]) -> bool:
    """Return True only for standalone text requests with no active draft/task/retry state."""
    if not cache_enabled():
        return False

    raw_text = (getattr(request, 'text', None) or '').strip()
    if not raw_text or len(raw_text) > MAX_CACHEABLE_QUERY_CHARS:
        return False
    if not normalize_query_text(raw_text):
        return False

    # Never bypass explicit UI controls, workflow mutations, retries, or refreshes.
    request_blockers = (
        getattr(request, 'intent', None),
        getattr(request, 'selection', None),
        getattr(request, 'task_id', None),
        getattr(request, 'candidate_task_id', None),
        getattr(request, 'expected_revision', None),
        getattr(request, 'routing_retry_of', None),
        _has_explicit_fields(getattr(request, 'fields', None)),
        getattr(request, 'attachments', None),
        bool(getattr(request, 'context_refresh', False)),
    )
    if any(request_blockers):
        return False

    context_blockers = (
        context.get('task_id'),
        context.get('draft_id'),
        context.get('attachment_document_ids'),
        context.get('can_continue'),
    )
    if any(context_blockers):
        return False

    return True


def is_store_eligible(
    decision: RouteDecision | None,
    request: Any,
    context: dict[str, Any],
) -> bool:
    """Return True only when decision is a self-contained, read-only RouteDecision."""
    if decision is None or not is_lookup_eligible(request, context):
        return False

    if decision.handler != 'domain_read':
        return False
    if decision.intent not in CACHEABLE_READ_INTENTS:
        return False
    if decision.relation not in ('standalone', 'switch_topic'):
        return False
    if decision.reported_context_relation not in (None, 'standalone', 'switch_topic'):
        return False

    if (
        decision.clarification is not None
        or decision.target_task_id is not None
        or decision.target_draft_id is not None
        or decision.master_targets
        or decision.document_fields
        or decision.explicit_fields
        or decision.conversational_reply is not None
    ):
        return False

    # Never cache analytics patches or incomplete dataset specs.
    if decision.analytics is not None:
        if decision.analytics.op != 'query' or not decision.analytics.dataset:
            return False

    # Prove every entity and date in decision has standalone message evidence (not last_read).
    try:
        validate_evidence(
            decision,
            getattr(request, 'text', '') or '',
            {**context, 'last_read': None},
        )
    except ValueError:
        return False

    return True


async def get_cached_route(
    organization_id: Any,
    request: Any,
    context: dict[str, Any],
) -> RouteDecision | None:
    """Look up a tenant-isolated cached RouteDecision, failing open on any error."""
    if not organization_id or not is_lookup_eligible(request, context):
        return None

    key = _cache_key(organization_id, getattr(request, 'text', '') or '', context)
    redis = None
    try:
        redis = await get_redis_client()
        raw = await redis.get(key)
        if not raw:
            return None
        decision = RouteDecision.model_validate_json(raw)
        if not is_store_eligible(decision, request, context):
            return None
        return decision
    except Exception as exc:
        logger.debug('Route cache lookup skipped (%s): %s', key, exc)
        return None
    finally:
        if redis is not None:
            try:
                await redis.aclose()
            except Exception:
                pass


async def store_cached_route(
    organization_id: Any,
    request: Any,
    context: dict[str, Any],
    decision: RouteDecision | None,
) -> bool:
    """Persist a validated, self-contained read-only RouteDecision AST to Redis."""
    if not organization_id or not is_store_eligible(decision, request, context):
        return False

    key = _cache_key(organization_id, getattr(request, 'text', '') or '', context)
    cached_payload = decision.model_copy(
        update={'relation': 'standalone', 'reported_context_relation': 'standalone'}
    )
    redis = None
    try:
        redis = await get_redis_client()
        await redis.set(key, cached_payload.model_dump_json(), ex=_ttl_seconds())
        return True
    except Exception as exc:
        logger.debug('Route cache store skipped (%s): %s', key, exc)
        return False
    finally:
        if redis is not None:
            try:
                await redis.aclose()
            except Exception:
                pass
