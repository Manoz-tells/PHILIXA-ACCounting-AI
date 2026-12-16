"""Read-only native purchase evidence. Shared by server and Windows helper."""
import hashlib
import json
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from app.services.tally.tally_connector import TallyError, name, value, decimal, quantity
from app.services.purchase.purchase_identity import exact_master, master_identity, master_fingerprint

MAX_RECORDS = 5000
PAGE_SIZE = 100


def validate_query(query):
    expected = {'supplier', 'supplier_id', 'items', 'from_date', 'to_date'}
    if not isinstance(query, dict) or set(query) != expected:
        raise TallyError('Invalid purchase history query.')
    if any(not isinstance(query[k], str) or not query[k] or len(query[k]) > 250 for k in ('supplier', 'supplier_id')):
        raise TallyError('Invalid history supplier.')
    try:
        start, end = date.fromisoformat(query['from_date']), date.fromisoformat(query['to_date'])
    except (ValueError, TypeError, KeyError):
        raise TallyError('Invalid history dates.')
    if not 0 <= (end-start).days <= 180:
        raise TallyError('History window exceeds 180 days.')
    if not isinstance(query['items'], list) or not 1 <= len(query['items']) <= 100:
        raise TallyError('Invalid history items.')
    for item in query['items']:
        if not isinstance(item, dict) or set(item) != {'name', 'id'} or any(not isinstance(v, str) or not v or len(v) > 250 for v in item.values()):
            raise TallyError('Invalid history item identity.')
    return query


def digest_query(query):
    return hashlib.sha256(json.dumps(query, sort_keys=True).encode()).hexdigest()


ALLOWED_PARTIAL_ISSUES = frozenset({'Discounted historical line needs review.'})
HISTORY_CACHE_TTL_SECONDS = 180


def history_cache_version_key(organization_id: str, company_id: str) -> str:
    return f'tally:hist_ver:v1:{organization_id}:{company_id}'


def history_cache_key(
    organization_id: str, company_id: str, credential_hash: str, version: str, query_digest: str
) -> str:
    return f'tally:hist_cache:v1:{organization_id}:{company_id}:{credential_hash}:{version}:{query_digest}'


def _decode_redis_text(raw) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, bytes):
        return raw.decode('utf-8')
    return str(raw)


async def read_cached_history(
    organization_id: str | None,
    company_id: str | None,
    credential_hash: str | None,
    query_digest: str,
) -> tuple[list[dict], datetime, list[str]] | None:
    """Best-effort tenant-scoped Redis read for recent verified live purchase history."""
    if not (organization_id and company_id and credential_hash and query_digest):
        return None
    redis = None
    try:
        from app.core.redis import get_redis_client
        redis = await get_redis_client()
        ver = _decode_redis_text(await redis.get(history_cache_version_key(organization_id, company_id))) or '0'
        raw = _decode_redis_text(await redis.get(
            history_cache_key(organization_id, company_id, credential_hash, ver, query_digest)
        ))
        if not raw:
            return None
        payload = json.loads(raw)
        collected = datetime.fromisoformat(payload['collected_at'])
        if collected.tzinfo is None:
            return None
        if (datetime.now(timezone.utc) - collected).total_seconds() > HISTORY_CACHE_TTL_SECONDS:
            return None
        records = payload.get('records')
        issues = payload.get('issues') or []
        if not isinstance(records, list) or not isinstance(issues, list):
            return None
        return records, collected, issues
    except Exception:
        return None
    finally:
        if redis is not None:
            try:
                await redis.aclose()
            except Exception:
                pass


async def write_cached_history(
    organization_id: str | None,
    company_id: str | None,
    credential_hash: str | None,
    query_digest: str,
    records: list[dict],
    collected_at: datetime,
    partial_issues: list[str],
) -> None:
    """Best-effort tenant-scoped Redis write for verified live purchase history."""
    if not (organization_id and company_id and credential_hash and query_digest):
        return
    redis = None
    try:
        from app.core.redis import get_redis_client
        redis = await get_redis_client()
        ver = _decode_redis_text(await redis.get(history_cache_version_key(organization_id, company_id))) or '0'
        key = history_cache_key(organization_id, company_id, credential_hash, ver, query_digest)
        body = json.dumps(
            {'collected_at': collected_at.isoformat(), 'records': records, 'issues': partial_issues},
            sort_keys=True,
        )
        await redis.set(key, body, ex=HISTORY_CACHE_TTL_SECONDS)
    except Exception:
        return
    finally:
        if redis is not None:
            try:
                await redis.aclose()
            except Exception:
                pass


async def invalidate_history_cache(organization_id: str | None, company_id: str | None) -> None:
    """O(1) version bump invalidating all cached purchase history keys for one company."""
    if not (organization_id and company_id):
        return
    redis = None
    try:
        from app.core.redis import get_redis_client
        redis = await get_redis_client()
        vkey = history_cache_version_key(organization_id, company_id)
        await redis.incr(vkey)
        await redis.expire(vkey, 86400)
    except Exception:
        return
    finally:
        if redis is not None:
            try:
                await redis.aclose()
            except Exception:
                pass


def evaluate_manifest_completeness(manifest: dict) -> tuple[bool, list[str]]:
    """Verify manifest completeness or bounded allowed-partial issues."""
    complete_flag = manifest.get('complete')
    raw_issues = manifest.get('issues')
    if complete_flag is True:
        return True, []
    if (complete_flag is False and isinstance(raw_issues, list) and raw_issues
            and set(raw_issues) <= ALLOWED_PARTIAL_ISSUES):
        return True, list(dict.fromkeys(raw_issues))
    return False, []


async def fetch_history_pages(
    operation_fn,
    db,
    company,
    query: dict,
    *,
    max_pages: int = 50,
    device=None,
    strict_binding: dict | None = None,
    now_fn=None,
    error_cls: type[Exception] = TallyError,
) -> tuple[dict, list[dict] | None, list[str]]:
    """Fetch manifest + paginated purchase_history_read records for one supplier."""
    op_kwargs = {'payload': query}
    if device is not None:
        op_kwargs['device'] = device
    manifest = await operation_fn(db, company, 'purchase_history_read', **op_kwargs)
    hashes = manifest.get('hashes')
    manifest_ok, partial_issues = evaluate_manifest_completeness(manifest)

    if strict_binding is not None:
        if (any(manifest.get(k) != v for k, v in strict_binding.items()) or
                not manifest_ok or not isinstance(hashes, list) or len(hashes) > max_pages or
                not re.fullmatch('[a-f0-9]{32}', str(manifest.get('generation', ''))) or
                type(manifest.get('count')) is not int or not 0 <= manifest['count'] <= MAX_RECORDS):
            raise error_cls('Incomplete history manifest')
        if now_fn is not None:
            try:
                collected = datetime.fromisoformat(manifest['collected_at'])
            except (KeyError, TypeError, ValueError):
                raise error_cls('History capture stale') from None
            if collected.tzinfo is None or not -60 <= (now_fn() - collected).total_seconds() <= 120:
                raise error_cls('History capture stale')
    else:
        if not manifest_ok:
            return manifest, None, ['Incomplete live history']
        if not isinstance(hashes, list) or len(hashes) > max_pages:
            return manifest, [], partial_issues

    records: list[dict] = []
    size = 0
    for page, expected in enumerate(hashes):
        page_kwargs = {'payload': query, 'generation': manifest['generation'], 'page': page}
        if device is not None:
            page_kwargs['device'] = device
        reply = await operation_fn(db, company, 'purchase_history_read', **page_kwargs)
        entries = reply.get('records')
        if strict_binding is not None:
            encoded = json.dumps(entries, sort_keys=True).encode()
            size += len(encoded)
            if (any(reply.get(k) != v for k, v in strict_binding.items()) or
                    reply.get('generation') != manifest['generation'] or reply.get('page') != page or
                    not isinstance(entries, list) or not 1 <= len(entries) <= PAGE_SIZE or size > 10_000_000 or
                    hashlib.sha256(encoded).hexdigest() != expected):
                raise error_cls('History page incomplete')
            records.extend(entries)
        elif isinstance(entries, list):
            records.extend(entries)

    if strict_binding is not None and len(records) != manifest['count']:
        raise error_cls('History row coverage mismatch')
    return manifest, records, partial_issues


def normalise_vouchers(vouchers, catalog, query):
    validate_query(query)
    party = exact_master(catalog, 'supplier', query['supplier'])
    if master_identity(party) != query['supplier_id']:
        raise TallyError('History supplier identity changed.')
    items = {}
    for requested in query['items']:
        item = exact_master(catalog, 'item', requested['name'])
        if master_identity(item) != requested['id']:
            raise TallyError('History item identity changed.')
        items[requested['name']] = item
    records, issues = [], []
    for voucher in vouchers:
        if value(voucher, 'ISCANCELLED').lower() == 'yes' or value(voucher, 'ISOPTIONAL').lower() == 'yes':
            continue
        if value(voucher, 'VOUCHERTYPENAME') != 'Purchase' or value(voucher, 'PARTYLEDGERNAME') != query['supplier']:
            continue
        raw = value(voucher, 'DATE')
        try:
            stamp = datetime.strptime(raw, '%Y%m%d').date().isoformat() if len(raw) == 8 else date.fromisoformat(raw).isoformat()
        except ValueError:
            issues.append('Purchase date unreadable.');continue
        if not query['from_date'] <= stamp <= query['to_date']:
            continue
        guid = value(voucher, 'GUID')
        alteration = value(voucher, 'ALTERID')
        if not guid or not alteration:
            issues.append('Voucher stable identity/alteration missing.');continue
        lines = voucher.findall('ALLINVENTORYENTRIES.LIST')
        for entry in lines:
            item_name = value(entry, 'STOCKITEMNAME')
            if item_name not in items:
                continue
            item = items[item_name];unit = value(item, 'BASEUNITS')
            try:
                if sum(value(v, 'STOCKITEMNAME') == item_name for v in lines) != 1:
                    raise TallyError('Repeated item rows require review.')
                rate_text = value(entry, 'RATE');rate_part, separator, rate_unit = rate_text.partition('/')
                if not separator or rate_unit.strip() != unit:
                    raise TallyError('History unit conversion unsupported.')
                qty = quantity(value(entry, 'BILLEDQTY'), unit)
                rate = decimal(rate_part)
                if qty <= 0 or rate <= 0:raise TallyError('Non-positive purchase history.')
                discount = value(entry, 'DISCOUNT') or '0'
                # Discount semantics must be explicit; never turn a discounted rate into a default.
                if decimal(discount.rstrip('%').strip()) != 0:
                    raise TallyError('Discounted historical line needs review.')
                amount = abs(decimal(value(entry, 'AMOUNT')))
                if abs(amount - qty*rate) > Decimal('.01'):
                    raise TallyError('History amount/rate treatment ambiguous.')
            except TallyError as exc:
                issues.append(str(exc));continue
            records.append(dict(voucher_id=guid, alteration_id=alteration, invoice_number=value(voucher, 'REFERENCE'),
                entry_date=stamp, supplier=query['supplier'], supplier_id=query['supplier_id'],
                supplier_fingerprint=master_fingerprint(party), item=item_name, item_id=master_identity(item),
                item_fingerprint=master_fingerprint(item), quantity=str(qty), unit=unit, rate=str(rate),
                amount=str(amount), discount=discount))
    records.sort(key=lambda r:(r['entry_date'],r['voucher_id'],r['item_id']),reverse=True)
    if len(records) > MAX_RECORDS:issues.append('History record limit exceeded.')
    return records[:MAX_RECORDS], sorted(set(issues))


async def execute(connector, company, identity, query, generation, page, journal_path):
    from app.services.tally.tally_sync_protocol import journal
    import time
    query = validate_query(query)
    binding = dict(company=company,identity=identity,query=digest_query(query))
    if generation is None:
        catalog = await connector.catalog(company)
        vouchers = await connector.collection('Voucher',company,query['to_date'],from_date=query['from_date'],
                                               supplier_query=query['supplier'])
        records, issues = normalise_vouchers(vouchers,catalog,query)
        generation = uuid.uuid4().hex
        pages = [records[i:i+PAGE_SIZE] for i in range(0,len(records),PAGE_SIZE)]
        captured = datetime.now(timezone.utc).isoformat()
        stored = dict(binding=binding, pages=pages, collected_at=captured, issues=issues)
        with journal(journal_path) as db:
            db.execute('DELETE FROM snapshots WHERE created < ?', (time.time()-600,))
            db.execute('INSERT INTO snapshots VALUES (?,?,?)', ('history:'+generation,json.dumps(stored),time.time()))
        return dict(**binding,generation=generation,collected_at=captured,complete=not issues,issues=issues,
                    hashes=[hashlib.sha256(json.dumps(p,sort_keys=True).encode()).hexdigest() for p in pages],count=len(records))
    if not isinstance(generation,str) or len(generation)!=32 or type(page) is not int:
        raise TallyError('Invalid history page.')
    with journal(journal_path) as db:
        record=db.execute('SELECT payload,created FROM snapshots WHERE key=?',('history:'+generation,)).fetchone()
    if not record or record[1] < time.time()-600:raise TallyError('History capture expired.')
    stored=json.loads(record[0])
    if stored['binding']!=binding or not 0<=page<len(stored['pages']):raise TallyError('History page scope mismatch.')
    return dict(**binding,generation=generation,page=page,records=stored['pages'][page])
