"""Bounded read-only supplier purchases, using the existing native history protocol."""
import asyncio
from datetime import datetime, timedelta
import difflib
from decimal import Decimal, InvalidOperation
import logging
import re
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.services.purchase import purchase_draft_service as drafts
from app.services.tally import tally_sync as sync
from app.services.purchase.purchase_identity import master_fingerprint, master_identity, normalized
from app.services.tally.tally_connector import TallyError, name, value
from app.services.tally.tally_purchase_history import (
    digest_query,
    fetch_history_pages,
    read_cached_history,
    validate_query,
    write_cached_history,
)
from app.services.tally.tally_supplier_codec import supplier_rows
from app.services.tally.tally_sync_protocol import deserialize_catalog


logger = logging.getLogger(__name__)


_MAX_LIVE_SUPPLIERS = 25


class _LiveEvidenceError(TallyError):
    """Raised when live Tally responded but evidence/manifest verification failed."""


def unavailable(reason, **extra):
    return {
        'response': reason,
        'status': 'needs_input',
        'data_source': 'unavailable',
        'history_complete': False,
        'response_kind': 'purchase_history',
        'can_resume': False,
        **extra,
    }


def _fmt_qty(val: Decimal) -> str:
    n = val.normalize()
    if n == n.to_integral_value():
        return str(n.quantize(Decimal('1')))
    return format(n, 'f')


def _fmt_money(val: Decimal) -> str:
    q = val.quantize(Decimal('0.01'))
    if q == q.to_integral_value():
        return str(q.quantize(Decimal('1')))
    return format(q, 'f')


def _fmt_inr(val: Decimal) -> str:
    """Format Decimal currency using Indian lakh/crore comma grouping."""
    raw = _fmt_money(val)
    sign = '-' if raw.startswith('-') else ''
    unsigned = raw[1:] if sign else raw
    int_part, dot, dec_part = unsigned.partition('.')
    if len(int_part) <= 3:
        grouped_int = int_part
    else:
        head = int_part[:-3]
        tail = int_part[-3:]
        parts = []
        while len(head) > 2:
            parts.append(head[-2:])
            head = head[:-2]
        if head:
            parts.append(head)
        grouped_int = ','.join(reversed(parts)) + ',' + tail
    return f"{sign}{grouped_int}{dot}{dec_part}"


def _compute_purchase_rankings(records: list[dict], ranking: str | None) -> dict | None:
    """Deterministically rank verified purchases using Decimal math without mixing units."""
    if not ranking or not records:
        return None
    item_buckets: dict[str, dict] = {}
    unit_buckets: dict[str, dict[str, dict]] = {}
    sup_buckets: dict[str, dict] = {}

    for idx, r in enumerate(records):
        item = (r.get('item') or '').strip()
        sup = (r.get('supplier') or '').strip()
        unit = (r.get('unit') or '').strip() or 'units'
        vid = (r.get('voucher_id') or '').strip() or f'line:{idx}'
        if not item:
            continue
        try:
            qty = Decimal(str(r.get('quantity') or '0'))
            amt = Decimal(str(r.get('amount') or '0'))
        except (InvalidOperation, ValueError):
            continue
        if qty <= 0 or amt < 0:
            continue

        ib = item_buckets.setdefault(item, {'item': item, 'amount': Decimal(0), 'qty_by_unit': {}, 'voucher_ids': set(), 'suppliers': []})
        ib['amount'] += amt
        ib['voucher_ids'].add(vid)
        ib['qty_by_unit'][unit] = ib['qty_by_unit'].get(unit, Decimal(0)) + qty
        if sup and sup not in ib['suppliers']:
            ib['suppliers'].append(sup)

        ub = unit_buckets.setdefault(unit, {}).setdefault(item, {'item': item, 'unit': unit, 'quantity': Decimal(0), 'amount': Decimal(0), 'suppliers': []})
        ub['quantity'] += qty
        ub['amount'] += amt
        if sup and sup not in ub['suppliers']:
            ub['suppliers'].append(sup)

        if sup:
            sb = sup_buckets.setdefault(sup, {'supplier': sup, 'amount': Decimal(0), 'voucher_ids': set(), 'items': set()})
            sb['amount'] += amt
            sb['voucher_ids'].add(vid)
            sb['items'].add(item)

    if not item_buckets:
        return None

    top_by_spend = [
        {
            'item': b['item'],
            'amount': _fmt_money(b['amount']),
            'vouchers': len(b['voucher_ids']),
            'suppliers': b['suppliers'],
            'qty_by_unit': {u: _fmt_qty(q) for u, q in sorted(b['qty_by_unit'].items())},
        }
        for b in sorted(item_buckets.values(), key=lambda x: (-x['amount'], x['item'].casefold()))
    ]

    top_by_qty_by_unit: dict[str, list[dict]] = {}
    for unit, items_map in sorted(unit_buckets.items()):
        ordered = sorted(items_map.values(), key=lambda x: (-x['quantity'], -x['amount'], x['item'].casefold()))
        top_by_qty_by_unit[unit] = [
            {
                'item': b['item'],
                'quantity': _fmt_qty(b['quantity']),
                'unit': b['unit'],
                'amount': _fmt_money(b['amount']),
                'suppliers': b['suppliers'],
            }
            for b in ordered[:3]
        ]

    top_suppliers = [
        {
            'supplier': b['supplier'],
            'amount': _fmt_money(b['amount']),
            'vouchers': len(b['voucher_ids']),
            'items_count': len(b['items']),
        }
        for b in sorted(sup_buckets.values(), key=lambda x: (-x['amount'], x['supplier'].casefold()))
    ]

    if ranking in ('latest', 'earliest') and records:
        ordered_dates = sorted(
            records,
            key=lambda r: (
                str(r.get('entry_date') or ''),
                int(r.get('alteration_id')) if str(r.get('alteration_id') or '').isdigit() else 0,
            ),
            reverse=(ranking == 'latest'),
        )
        lr = ordered_dates[0]
        amt_str = _fmt_inr(Decimal(str(lr.get('amount') or '0')))
        qty_str = _fmt_qty(Decimal(str(lr.get('quantity') or '0')))
        unit_str = (lr.get('unit') or 'units').strip()
        label = 'Sabse pehli purchase' if ranking == 'earliest' else 'Sabse latest purchase'
        headline = (
            f"{label} (**{lr.get('entry_date') or 'N/A'}**) **{lr.get('supplier') or 'Verified supplier'}** se hui: "
            f"**{lr.get('item') or 'Item'}** ({qty_str} {unit_str} · **₹{amt_str}**)."
        )
    elif ranking == 'top_supplier' and top_suppliers:
        ts = top_suppliers[0]
        bill_lbl = 'bill' if ts['vouchers'] == 1 else 'bills'
        headline = (
            f"Sabse zyada purchase **{ts['supplier']}** se hui: "
            f"**₹{_fmt_inr(Decimal(ts['amount']))}** ({ts['vouchers']} {bill_lbl}, {ts['items_count']} items)."
        )
    else:
        top_s = top_by_spend[0]
        qty_desc = ', '.join(f"{q} {u}" for u, q in top_s['qty_by_unit'].items())
        sup_desc = ', '.join(top_s['suppliers']) if top_s['suppliers'] else 'Verified supplier'
        qty_parts = []
        for u, rows in top_by_qty_by_unit.items():
            max_q = Decimal(rows[0]['quantity'])
            ties = [row for row in rows if Decimal(row['quantity']) == max_q]
            if len(ties) > 1:
                qty_parts.append(f"**{ties[0]['item']}** (+{len(ties) - 1} aur, {rows[0]['quantity']} {u} each)")
            else:
                qty_parts.append(f"**{rows[0]['item']}** ({rows[0]['quantity']} {u})")
        if ranking == 'top_qty' and len(top_by_qty_by_unit) == 1:
            only_rows = next(iter(top_by_qty_by_unit.values()))
            lead = only_rows[0]
            headline = (
                f"Quantity ke hisaab se sabse zyada **{lead['item']}** kharida gaya "
                f"(**{lead['quantity']} {lead['unit']}** · ₹{_fmt_inr(Decimal(lead['amount']))}); "
                f"spend ke hisaab se top: **{top_s['item']}** (**₹{_fmt_inr(Decimal(top_s['amount']))}**)."
            )
        else:
            headline = (
                f"Sabse zyada purchase spend **{top_s['item']}** par hua "
                f"(**₹{_fmt_inr(Decimal(top_s['amount']))}** · {qty_desc} · {sup_desc})"
            )
            if qty_parts:
                headline += f"; quantity ke hisaab se top: {', '.join(qty_parts)}."
            else:
                headline += "."

    return {
        'mode': ranking,
        'headline': headline,
        'top_by_spend': top_by_spend[:5],
        'top_by_qty_by_unit': top_by_qty_by_unit,
        'top_suppliers': top_suppliers[:5],
    }


def _norm_rate(raw: str) -> str:
    text = (raw or '').strip()
    if not text:
        return ''
    try:
        dec = Decimal(text)
    except (InvalidOperation, ValueError):
        return text
    if dec == dec.to_integral_value():
        return str(dec.quantize(Decimal('1')))
    return str(dec.quantize(Decimal('0.01')) if dec.as_tuple().exponent < -2 else dec.normalize())


def _item_matches(item_text: str, item_filter: str | None) -> bool:
    if not item_filter or item_filter == '*':
        return True
    needle = normalized(item_filter)
    hay = normalized(item_text)
    return bool(needle and (hay == needle or needle in hay))


def _verified_action_records(actions, supplier_name: str | None, start_iso: str, end_iso: str,
                             existing_vouchers: set[str], *, allowed_ops: tuple[str, ...],
                             after_ts=None, item_filter: str | None = None) -> list[dict]:
    """Convert verified TallyAction purchase/receipt vouchers into normalized history rows."""
    from app.services.tally.tally_multi_purchase_service import action_lines

    out: list[dict] = []
    target = normalized(supplier_name) if supplier_name else None
    for action in actions:
        payload = action.payload or {}
        op = payload.get('operation')
        if op not in allowed_ops:
            continue
        if op != 'goods_receipt' and after_ts is not None and action.created_at <= after_ts:
            continue
        party = (payload.get('party') or '').strip()
        if target and normalized(party) != target:
            continue
        if not party:
            continue
        entry_date = (payload.get('date') or '').strip()
        if not (start_iso <= entry_date <= end_iso):
            continue
        voucher_id = (payload.get('guid') or '').strip() or f'action-{action.created_at.isoformat()}'
        if voucher_id in existing_vouchers:
            continue
        invoice_no = (payload.get('invoice_number') or payload.get('tracking') or '').strip()
        label = 'Receipt Note' if op == 'goods_receipt' else 'Verified Tally Voucher'
        for line in action_lines(payload):
            line_item = (line.get('item') or '').strip()
            if not line_item or not _item_matches(line_item, item_filter):
                continue
            try:
                qty = Decimal(str(line.get('quantity') or '0'))
                rate = Decimal(str(line.get('rate') or '0'))
            except (InvalidOperation, ValueError):
                continue
            if qty <= 0 or rate < 0:
                continue
            amount = (qty * rate).quantize(Decimal('0.01'))
            out.append({
                'voucher_id': voucher_id,
                'voucher_type': 'Receipt Note' if op == 'goods_receipt' else 'Purchase',
                'invoice_number': invoice_no,
                'entry_date': entry_date,
                'supplier': supplier_name or party,
                'item': line_item,
                'quantity': _fmt_qty(qty),
                'unit': str(line.get('unit') or '').strip(),
                'rate': _fmt_money(rate),
                'amount': str(amount),
                'source_label': label,
            })
    return out


async def _load_db_history(db, company_id: str, supplier_name: str | None, start_iso: str, end_iso: str,
                           *, include_cache: bool, existing_vouchers: set[str],
                           item_filter: str | None = None,
                           supplier_filter_set: set[str] | None = None):
    """Load verified TallyAction rows and optionally PurchaseHistoryCache rows from PostgreSQL."""
    if not hasattr(db, 'scalars'):
        return [], None
    from app.models.tally import TallyAction
    from app.models.purchase_agent import PurchaseHistoryCache

    cache_records: list[dict] = []
    cache_collected_at = None
    cache_ts_by_supplier: dict[str, datetime] = {}
    newest_ts = None
    seen_vouchers = set(existing_vouchers)
    target = normalized(supplier_name) if supplier_name else None

    if include_cache:
        cache_rows = (await db.scalars(
            select(PurchaseHistoryCache)
            .where(PurchaseHistoryCache.company_id == company_id, PurchaseHistoryCache.status == 'ready')
            .order_by(PurchaseHistoryCache.collected_at.desc(), PurchaseHistoryCache.updated_at.desc())
        )).all()
        seen_suppliers: set[str] = set()
        for row in cache_rows:
            row_sup = ((row.query or {}).get('supplier') or '').strip()
            row_sup_norm = normalized(row_sup)
            if target and row_sup_norm != target:
                continue
            if supplier_filter_set is not None and row_sup_norm not in supplier_filter_set:
                continue
            if row_sup_norm and row_sup_norm in seen_suppliers:
                continue
            raw_recs = (row.data or {}).get('records') or []
            filtered = [
                {**r, 'voucher_type': r.get('voucher_type') or 'Purchase', 'supplier': r.get('supplier') or row_sup}
                for r in raw_recs
                if start_iso <= (r.get('entry_date') or '') <= end_iso and _item_matches(r.get('item') or '', item_filter)
            ]
            if target:
                if filtered or cache_collected_at is None:
                    cache_records = filtered
                    newest_ts = row.collected_at
                    cache_collected_at = row.collected_at.isoformat() if row.collected_at else None
                    for r in filtered:
                        if r.get('voucher_id'):
                            seen_vouchers.add(str(r['voucher_id']))
                    if filtered:
                        break
            else:
                if row_sup_norm:
                    seen_suppliers.add(row_sup_norm)
                if row.collected_at:
                    cache_ts_by_supplier[row_sup_norm] = row.collected_at
                    if cache_collected_at is None or row.collected_at.isoformat() > cache_collected_at:
                        cache_collected_at = row.collected_at.isoformat()
                for r in filtered:
                    if r.get('voucher_id'):
                        seen_vouchers.add(str(r['voucher_id']))
                cache_records.extend(filtered)

    actions = (await db.scalars(
        select(TallyAction)
        .where(TallyAction.company_id == company_id, TallyAction.status == 'verified')
        .order_by(TallyAction.created_at.desc())
    )).all()
    allowed_ops = ('goods_receipt', 'purchase_multi', 'purchase_gst') if include_cache else ('goods_receipt',)
    action_records = _verified_action_records(
        actions, supplier_name, start_iso, end_iso, seen_vouchers,
        allowed_ops=allowed_ops,
        after_ts=newest_ts if (include_cache and supplier_name) else None,
        item_filter=item_filter,
    )
    if include_cache and supplier_name is None and cache_ts_by_supplier:
        filtered_actions = []
        action_ts_by_id = {
            ((a.payload or {}).get('guid') or '').strip() or f'action-{a.created_at.isoformat()}': a.created_at
            for a in actions
        }
        for rec in action_records:
            sup_k = normalized(rec.get('supplier'))
            c_ts = cache_ts_by_supplier.get(sup_k)
            a_ts = action_ts_by_id.get(rec['voucher_id'])
            if rec.get('voucher_type') == 'Purchase' and c_ts is not None and a_ts is not None and a_ts <= c_ts:
                continue
            if supplier_filter_set is not None and sup_k not in supplier_filter_set:
                continue
            filtered_actions.append(rec)
        action_records = filtered_actions
    elif supplier_filter_set is not None and supplier_name is None:
        action_records = [r for r in action_records if normalized(r.get('supplier')) in supplier_filter_set]

    return cache_records + action_records, cache_collected_at


def _catalog_suppliers(catalog: dict) -> list:
    if catalog.get('groups'):
        return supplier_rows(catalog)
    return [r for r in catalog.get('ledgers', []) if value(r, 'PARENT') == 'Sundry Creditors']


def _resolve_supplier_targets(catalog: dict, supplier: str | None) -> tuple[list, list[dict], str | None]:
    """Return (resolved_ledgers, ambiguity_choices, not_found_message)."""
    suppliers = _catalog_suppliers(catalog)
    if supplier is None:
        return suppliers, [], None
    q_norm = normalized(supplier)
    exact = [l for l in suppliers if normalized(name(l)) == q_norm]
    if len(exact) == 1:
        return exact, [], None
    if len(exact) > 1:
        choices = [{'name': name(l), 'supplier': name(l)} for l in exact[:10]]
        return [], choices, 'Exact supplier naam ambiguous hai; neeche se exact supplier select karein.'
    partial = [l for l in suppliers if q_norm and q_norm in normalized(name(l))]
    if len(partial) == 1:
        return partial, [], None
    if len(partial) > 1:
        choices = [{'name': name(l), 'supplier': name(l)} for l in partial[:10]]
        names = ', '.join(name(l) for l in partial[:5])
        return [], choices, f"'{supplier}' se {len(partial)} suppliers match hote hain ({names}). Kaunsa supplier dekhna hai?"
    by_norm = {normalized(name(l)): l for l in suppliers if name(l)}
    close_keys = difflib.get_close_matches(q_norm, list(by_norm.keys()), n=5, cutoff=0.78)
    close = [by_norm[k] for k in close_keys]
    if len(close) == 1:
        return close, [], None
    if len(close) > 1:
        choices = [{'name': name(l), 'supplier': name(l)} for l in close[:10]]
        names = ', '.join(name(l) for l in close[:5])
        return [], choices, f"'{supplier}' se milte-julte {len(close)} suppliers mile ({names}). Kaunsa supplier dekhna hai?"
    others = [l for l in catalog.get('ledgers', []) if normalized(name(l)) == q_norm]
    if len(others) == 1:
        return [], [], f"'{supplier}' Tally mein `{value(others[0], 'PARENT')}` group mein hai; `Sundry Creditors` supplier group verify nahi hua."
    return [], [], f"'{supplier}' naam ka verified supplier Tally masters mein nahi mila."


def _resolve_item_filter(catalog: dict, item_name: str | None) -> tuple[str | None, list[dict], str | None]:
    """Resolve user item text against Tally stock items; return (resolved_item, choices, message)."""
    if not item_name or item_name == '*':
        return None, [], None
    items = catalog.get('items', []) if catalog else []
    if not items:
        return item_name, [], None
    q_norm = normalized(item_name)
    exact = [i for i in items if normalized(name(i)) == q_norm]
    if len(exact) == 1:
        return name(exact[0]), [], None
    if len(exact) > 1:
        choices = [{'name': name(i), 'item_name': name(i)} for i in exact[:10]]
        return None, choices, f"'{item_name}' naam ke {len(exact)} stock items mile; exact item batayein."
    partial = [i for i in items if q_norm and q_norm in normalized(name(i))]
    if len(partial) == 1:
        return name(partial[0]), [], None
    if len(partial) > 1:
        choices = [{'name': name(i), 'item_name': name(i)} for i in partial[:10]]
        names = ', '.join(name(i) for i in partial[:5])
        return None, choices, f"'{item_name}' se {len(partial)} stock items match hote hain ({names}). Kaunse item ki purchases dekhni hain?"
    by_norm = {normalized(name(i)): i for i in items if name(i)}
    close_keys = difflib.get_close_matches(q_norm, list(by_norm.keys()), n=5, cutoff=0.75)
    close = [by_norm[k] for k in close_keys]
    if len(close) == 1:
        return name(close[0]), [], None
    if len(close) > 1:
        choices = [{'name': name(i), 'item_name': name(i)} for i in close[:10]]
        names = ', '.join(name(i) for i in close[:5])
        return None, choices, f"'{item_name}' se milte-julte {len(close)} items mile ({names}). Kaunsa item dekhna hai?"
    return None, [], f"'{item_name}' stock item Tally masters mein nahi mila."


async def _fetch_live_supplier_history(
    db, company, identity: str, party, items: list, start, end, *,
    prebound_device=None, skip_commit: bool = False,
) -> tuple[list[dict], datetime, list[str]]:
    """Fetch verified native history for one supplier; return (records, collected_at, partial_issues)."""
    query = validate_query({
        'supplier': name(party),
        'supplier_id': master_identity(party),
        'items': [{'name': name(i), 'id': master_identity(i)} for i in items],
        'from_date': start.isoformat(),
        'to_date': end.isoformat(),
    })
    from app.models.tally import TallyDevice
    q_digest = digest_query(query)
    can_cache = (
        isinstance(prebound_device, TallyDevice)
        and bool(getattr(prebound_device, 'credential_hash', None))
        and bool(getattr(company, 'organization_id', None))
    )
    if can_cache:
        cached = await read_cached_history(
            company.organization_id, company.id, prebound_device.credential_hash, q_digest
        )
        if cached is not None:
            return cached
    if not skip_commit:
        await db.commit()  # No transaction/row lock held during connector I/O.
    binding = {'company': company.name, 'identity': identity, 'query': q_digest}
    manifest, records, partial_issues = await fetch_history_pages(
        sync.operation, db, company, query,
        max_pages=50, device=prebound_device, strict_binding=binding,
        now_fn=sync.now, error_cls=_LiveEvidenceError,
    )
    collected = datetime.fromisoformat(manifest['collected_at'])
    indexed = {master_identity(i): i for i in items}
    seen = set()
    normalized_records = []
    for row in records:
        try:
            item = indexed[row['item_id']]
            qty, rate, amount = (Decimal(row[k]) for k in ('quantity', 'rate', 'amount'))
        except (KeyError, TypeError, ValueError, InvalidOperation):
            raise _LiveEvidenceError('History source evidence invalid') from None
        key = (row.get('voucher_id'), row.get('item_id'))
        if (key in seen or not row.get('voucher_id') or not row.get('alteration_id') or
            row.get('supplier_id') != query['supplier_id'] or row.get('supplier') != name(party) or
            row.get('supplier_fingerprint') != master_fingerprint(party) or
            row.get('item_fingerprint') != master_fingerprint(item) or row.get('item') != name(item) or
            row.get('unit') != value(item, 'BASEUNITS') or not start.isoformat() <= row.get('entry_date', '') <= end.isoformat() or
            not all(v.is_finite() and v > 0 for v in (qty, rate, amount)) or
            abs(qty * rate - amount) > Decimal('.01') or Decimal(str(row.get('discount', '0')).rstrip('%')) != 0):
            raise _LiveEvidenceError('History source evidence invalid')
        seen.add(key)
        normalized_records.append({**row, 'voucher_type': row.get('voucher_type') or 'Purchase'})
    if can_cache:
        await write_cached_history(
            company.organization_id, company.id, prebound_device.credential_hash,
            q_digest, normalized_records, collected, partial_issues,
        )
    return normalized_records, collected, partial_issues


def _summarize_records(records: list[dict]) -> list[dict]:
    """Group records by (supplier, item, voucher_type) using Decimal totals."""
    buckets: dict[tuple[str, str, str], dict] = {}
    for r in records:
        sup = (r.get('supplier') or '').strip()
        item = (r.get('item') or '').strip()
        vtype = r.get('voucher_type') or ('Receipt Note' if r.get('source_label') == 'Receipt Note' else 'Purchase')
        try:
            qty = Decimal(str(r.get('quantity') or '0'))
            amt = Decimal(str(r.get('amount') or '0'))
        except (InvalidOperation, ValueError):
            continue
        b = buckets.setdefault((sup, item, vtype), {
            'supplier': sup,
            'item': item,
            'voucher_type': vtype,
            'quantity': Decimal(0),
            'amount': Decimal(0),
            'unit': (r.get('unit') or '').strip(),
            'rates': [],
            'vouchers': 0,
        })
        b['quantity'] += qty
        b['amount'] += amt
        b['vouchers'] += 1
        if not b['unit'] and r.get('unit'):
            b['unit'] = str(r['unit']).strip()
        r_norm = _norm_rate(str(r.get('rate') or ''))
        if r_norm and r_norm not in b['rates']:
            b['rates'].append(r_norm)
    out = []
    for b in sorted(buckets.values(), key=lambda x: (x['supplier'].casefold(), x['item'].casefold(), x['voucher_type'])):
        out.append({
            'supplier': b['supplier'],
            'item': b['item'],
            'voucher_type': b['voucher_type'],
            'quantity': _fmt_qty(b['quantity']),
            'unit': b['unit'],
            'amount': _fmt_money(b['amount']),
            'rates': b['rates'],
            'vouchers': b['vouchers'],
        })
    return out


def _supplier_totals(grouped: list[dict]) -> tuple[str, dict[str, str]]:
    """Compute exact Decimal grand total and per-supplier subtotals from grouped summary rows."""
    grand = Decimal(0)
    by_sup: dict[str, Decimal] = {}
    for g in grouped:
        try:
            amt = Decimal(str(g.get('amount') or '0'))
        except (InvalidOperation, ValueError):
            continue
        sup = (g.get('supplier') or '').strip()
        grand += amt
        if sup:
            by_sup[sup] = by_sup.get(sup, Decimal(0)) + amt
    return _fmt_money(grand), {k: _fmt_money(v) for k, v in by_sup.items()}


def _format_history_response(
    *,
    company_name: str,
    supplier_scope: str | None,
    item_scope: str | None,
    start_iso: str,
    end_iso: str,
    default_window: bool,
    data_source: str,
    history_complete: bool,
    records: list[dict],
    grouped: list[dict],
    partial_suppliers: dict[str, list[str]],
    failed_suppliers: list[str],
    truncated_note: str | None = None,
    snapshot_note: str | None = None,
    ranking_headline: str | None = None,
) -> str:
    if supplier_scope and item_scope:
        title_scope = f"**{supplier_scope}** se **{item_scope}** ki purchases"
    elif supplier_scope:
        title_scope = f"**{supplier_scope}** se purchases"
    elif item_scope:
        title_scope = f"**{item_scope}** kis-kis supplier se kharida"
    else:
        title_scope = "Kis supplier se kaunsa stock kharida (Purchase History)"

    if data_source == 'live' and history_complete:
        source_label = 'Live Tally (complete verified coverage)'
    elif data_source == 'live':
        source_label = 'Live Tally (partial coverage — detail neeche dekhein)'
    else:
        source_label = 'Saved/Cached verified records (Tally abhi live nahi hai — complete live history nahi)'

    period_suffix = ' (default 180 din window)' if default_window else ''
    lines = []
    if ranking_headline:
        lines.extend([ranking_headline, ""])
    lines.extend([
        f"**{company_name}** — {title_scope}",
        f"Period: {start_iso} se {end_iso}{period_suffix} | Source: {source_label}",
    ])
    if snapshot_note:
        lines.append(snapshot_note)
    if truncated_note:
        lines.append(truncated_note)
    if partial_suppliers:
        parts = [f"{s} ({'; '.join(rs)})" for s, rs in sorted(partial_suppliers.items())]
        lines.append("Partial coverage warning (discounted/excluded lines): " + ', '.join(parts))
    if failed_suppliers:
        lines.append("Live coverage incomplete for: " + ', '.join(failed_suppliers))
    lines.append("")

    if grouped:
        line_limit = 50 if supplier_scope else 10
        lines.append("Supplier & Item summary:")
        by_sup: dict[str, list[dict]] = {}
        for g in grouped:
            by_sup.setdefault(g['supplier'], []).append(g)
        for sup, items_list in by_sup.items():
            if not supplier_scope:
                lines.append(f"**{sup}:**")
            for g in items_list:
                unit_s = f" {g['unit']}" if g['unit'] else ''
                rate_s = ' @ ' + '/'.join(f"₹{r}" for r in g['rates']) if g['rates'] else ''
                kind_s = 'Receipt Note' if g['voucher_type'] == 'Receipt Note' else 'Purchase'
                prefix = "  - " if not supplier_scope else "- "
                lines.append(
                    f"{prefix}{g['item']}: **{g['quantity']}{unit_s}** ({kind_s}, {g['vouchers']} voucher{'s' if g['vouchers'] != 1 else ''}{rate_s}) = **₹{g['amount']}**"
                )
        lines.append("")
        lines.append("Recent voucher lines:")
        for row in records[:line_limit]:
            src = row.get('source_label') or ('Receipt Note' if row.get('voucher_type') == 'Receipt Note' else 'Tally Purchase line')
            sup_tag = '' if supplier_scope else f"[{row['supplier']}] "
            lines.append(
                f"- **{row['entry_date']}:** {sup_tag}{row['item']} — {row['quantity']} {row.get('unit', '')} × ₹{row['rate']} = **₹{row['amount']}** ({src}); bill `{row.get('invoice_number') or 'reference missing'}`"
            )
    elif history_complete:
        line_limit = 50 if supplier_scope else 10
        item_note = f" (item: {item_scope})" if item_scope else ''
        lines.append(f"Is verified period aur covered stock items mein koi matching Purchase voucher line nahi mili{item_note}.")
    else:
        line_limit = 50 if supplier_scope else 10
        lines.append("Complete live coverage verify nahi hui (discounted lines ya partial connector response ke karan koi matching line verify nahi ho saki); isliye zero purchases assume nahi kiya gaya.")

    if len(records) > line_limit:
        lines.append(f"Pehli {line_limit}/{len(records)} recent voucher lines dikhayi hain; poore details ke liye specific supplier ya narrower period de sakte hain.")
    return '\n'.join(lines)


async def read(db, principal, company_id, supplier=None, from_date=None, to_date=None, *, item_name=None, ranking=None):
    # A default search window is explicitly labelled, never an invented invoice date.
    today = datetime.now(ZoneInfo('Asia/Kolkata')).date()
    default_window = (from_date is None and to_date is None)
    try:
        end = today if to_date is None else today.fromisoformat(to_date)
        start = end - timedelta(days=180) if from_date is None else today.fromisoformat(from_date)
    except (ValueError, TypeError):
        return unavailable('Purchase history ka valid date range batayein (YYYY-MM-DD).')
    if not 0 <= (end - start).days <= 180 or end > today:
        return unavailable('Purchase history ke liye 180 din tak ka non-future date range dein.')
    period_info = {'from': start.isoformat(), 'to': end.isoformat(), 'from_date': start.isoformat(), 'to_date': end.isoformat(), 'default': default_window}

    company = await drafts.company_for(db, principal, company_id)
    identity, device_id = company.identity, company.device_id
    snapshot = None
    catalog = None
    stale_snapshot_note = None
    targets: list = []
    resolved_item = item_name if (item_name and item_name != '*') else None
    live_protocol_started = False
    partial_suppliers: dict[str, list[str]] = {}
    failed_suppliers: list[str] = []
    truncated_note = None
    all_records: list[dict] = []
    collected_latest = None

    try:
        async with asyncio.timeout(65 if supplier is None else 45):
            snapshot = await sync.saved_snapshot(db, company)
            if snapshot is not None:
                catalog = deserialize_catalog(snapshot.catalog)
                # Clarify ambiguous supplier/item names immediately from existing catalog
                # before spending time on live snapshot capture or voucher scans.
                _, pre_sup_choices, pre_sup_msg = _resolve_supplier_targets(catalog, supplier)
                if pre_sup_choices:
                    return unavailable(pre_sup_msg, tally_choices=pre_sup_choices, needs_clarification=True, period=period_info)
                if resolved_item:
                    _, pre_item_choices, pre_item_msg = _resolve_item_filter(catalog, resolved_item)
                    if pre_item_choices:
                        return unavailable(pre_item_msg, tally_choices=pre_item_choices, needs_clarification=True, period=period_info)
            if snapshot is None or sync.now() - snapshot.collected_at > timedelta(minutes=15):
                try:
                    async with asyncio.timeout(12):
                        captured = await sync.capture_snapshot(db, company)
                    catalog = deserialize_catalog(captured['catalog'])
                except (TallyError, TimeoutError) as exc:
                    if snapshot is not None:
                        stale_snapshot_note = f"Note: Saved master snapshot stale hai (collected_at: {snapshot.collected_at.isoformat()})."
                    if not (snapshot is not None and (isinstance(exc, TimeoutError) or 'timeout' in str(exc).casefold())):
                        raise
            targets, sup_choices, sup_msg = _resolve_supplier_targets(catalog, supplier)
            if sup_choices:
                return unavailable(sup_msg, tally_choices=sup_choices, needs_clarification=True, period=period_info)
            if sup_msg:
                return {
                    'response': f"**{company.name}** — {sup_msg}\nPeriod: {start.isoformat()} se {end.isoformat()}",
                    'status': 'completed',
                    'response_kind': 'purchase_history',
                    'data_source': 'live',
                    'history_complete': True,
                    'history_records': [],
                    'history_count': 0,
                    'period': period_info,
                    'can_resume': False,
                }
            if resolved_item:
                resolved_item, item_choices, item_msg = _resolve_item_filter(catalog, resolved_item)
                if item_choices:
                    return unavailable(item_msg, tally_choices=item_choices, needs_clarification=True, period=period_info)
                if item_msg:
                    return {
                        'response': f"**{company.name}** — {item_msg}\nPeriod: {start.isoformat()} se {end.isoformat()}",
                        'status': 'completed',
                        'response_kind': 'purchase_history',
                        'data_source': 'live',
                        'history_complete': True,
                        'history_records': [],
                        'history_count': 0,
                        'period': period_info,
                        'can_resume': False,
                    }
            items = catalog.get('items', [])
            # No partial catalog silently becomes "no purchases".
            if not 1 <= len(items) <= 100:
                return unavailable('Is company ki item coverage ke liye narrower purchase report chahiye; history complete verify nahi hui.', period=period_info)
            if supplier is None and not targets:
                return {
                    'response': f"**{company.name}** — Is company mein abhi koi Sundry Creditors supplier verify nahi hai.\nPeriod: {start.isoformat()} se {end.isoformat()}",
                    'status': 'completed',
                    'response_kind': 'purchase_history',
                    'data_source': 'live',
                    'history_complete': True,
                    'history_records': [],
                    'history_count': 0,
                    'period': period_info,
                    'can_resume': False,
                }
            total_targets = len(targets)
            if supplier is None and total_targets > _MAX_LIVE_SUPPLIERS:
                truncated_note = f"Note: Pehle {_MAX_LIVE_SUPPLIERS}/{total_targets} suppliers scan kiye gaye; baaqi suppliers ke liye supplier ya item ka naam batayein."
                targets = targets[:_MAX_LIVE_SUPPLIERS]

            if len(targets) == 1 and supplier is not None:
                # Single-supplier strict behavior: fail closed on incomplete/corrupt manifest without partial DB mix.
                from app.models.tally import TallyDevice
                party = targets[0]
                dev = await sync.bound_device(db, company)
                prebound = dev if isinstance(dev, TallyDevice) else None
                recs, collected, p_issues = await _fetch_live_supplier_history(
                    db, company, identity, party, items, start, end,
                    prebound_device=prebound,
                )
                live_protocol_started = True
                collected_latest = collected
                if p_issues:
                    partial_suppliers[name(party)] = p_issues
                all_records.extend(recs)
            else:
                # All-suppliers mode: resolve device + release DB transaction once, then scan concurrently.
                from app.models.tally import TallyDevice
                dev = await sync.bound_device(db, company)
                prebound = dev if isinstance(dev, TallyDevice) else None
                await db.commit()
                # Windows connector holds a single local lock on Tally port 9000; serialize
                # per-supplier bridge jobs so later suppliers do not starve in the queue.
                sem = asyncio.Semaphore(1)

                async def _scan_one(party):
                    async with sem:
                        try:
                            async with asyncio.timeout(18):
                                recs, collected, p_issues = await _fetch_live_supplier_history(
                                    db, company, identity, party, items, start, end,
                                    prebound_device=prebound, skip_commit=True,
                                )
                            return ('ok', name(party), recs, collected, p_issues)
                        except _LiveEvidenceError as exc:
                            return ('tamper', name(party), exc, None, None)
                        except (TallyError, TimeoutError):
                            return ('fail', name(party), None, None, None)

                scan_results = await asyncio.gather(*(_scan_one(party) for party in targets))
                for status_tag, sup_name, payload_or_recs, collected, p_issues in scan_results:
                    if status_tag == 'tamper':
                        raise payload_or_recs
                    if status_tag == 'fail':
                        failed_suppliers.append(sup_name)
                    else:
                        live_protocol_started = True
                        if collected_latest is None or collected > collected_latest:
                            collected_latest = collected
                        if p_issues:
                            partial_suppliers[sup_name] = p_issues
                        all_records.extend(payload_or_recs)

            if not live_protocol_started:
                raise TallyError('No live supplier history collected')

            # Recheck grants/device/master identity after transport, including a concurrent refresh.
            current = await drafts.company_for(db, principal, company_id)
            await db.refresh(current)
            await drafts.company_for(db, principal, company_id)
            if current.identity != identity or current.device_id != device_id:
                raise TallyError('Company changed')
            await sync.bound_device(db, current)
            latest = await sync.saved_snapshot(db, current)
            if latest:
                fresh = deserialize_catalog(latest.catalog)
                fresh_sup_map = {normalized(name(s)): s for s in _catalog_suppliers(fresh)}
                for party in targets:
                    fresh_party = fresh_sup_map.get(normalized(name(party)))
                    if fresh_party is None or master_fingerprint(fresh_party) != master_fingerprint(party):
                        raise TallyError('Masters changed during history read')
                fresh_item_map = {normalized(name(i)): i for i in fresh.get('items', [])}
                for item in items:
                    fresh_item = fresh_item_map.get(normalized(name(item)))
                    if fresh_item is None or master_fingerprint(fresh_item) != master_fingerprint(item):
                        raise TallyError('Masters changed during history read')
    except (TallyError, TimeoutError, ValueError, KeyError, TypeError, InvalidOperation) as exc:
        logger.warning('supplier_purchase_read_failed company=%s err_type=%s reason=%s', company_id, type(exc).__name__, str(exc)[:200])
        if not isinstance(exc, _LiveEvidenceError) and not live_protocol_started and company is not None and hasattr(db, 'scalars'):
            await drafts.company_for(db, principal, company_id)
            resolved_sup_name = name(targets[0]) if len(targets) == 1 and supplier is not None else None
            if supplier is not None and resolved_sup_name is None and targets == [] and catalog is None:
                resolved_sup_name = supplier
            fallback_item = resolved_item or (item_name if item_name and item_name != '*' else None)
            if supplier is None or resolved_sup_name:
                fallback, cache_collected_at = await _load_db_history(
                    db, company.id, resolved_sup_name, start.isoformat(), end.isoformat(),
                    include_cache=True, existing_vouchers=set(), item_filter=fallback_item,
                )
                if fallback:
                    fallback.sort(key=lambda r: (r.get('entry_date', ''), r.get('voucher_id', '')), reverse=True)
                    grouped = _summarize_records(fallback)
                    ranking_summary = _compute_purchase_rankings(fallback, ranking)
                    if ranking == 'top_qty':
                        grouped.sort(key=lambda g: (-Decimal(str(g.get('quantity') or '0')), -Decimal(str(g.get('amount') or '0'))))
                    elif ranking in ('top_spend', 'top_supplier'):
                        grouped.sort(key=lambda g: (-Decimal(str(g.get('amount') or '0')), g.get('item', '').casefold()))
                    total_amount, supplier_totals = _supplier_totals(grouped)
                    resp = _format_history_response(
                        company_name=company.name,
                        supplier_scope=resolved_sup_name,
                        item_scope=fallback_item,
                        start_iso=start.isoformat(),
                        end_iso=end.isoformat(),
                        default_window=default_window,
                        data_source='cached',
                        history_complete=False,
                        records=fallback,
                        grouped=grouped,
                        partial_suppliers={},
                        failed_suppliers=[],
                        snapshot_note=stale_snapshot_note,
                        ranking_headline=ranking_summary['headline'] if ranking_summary else None,
                    )
                    cached_out = {
                        'response': resp,
                        'status': 'completed',
                        'response_kind': 'purchase_history',
                        'company': company.name,
                        'data_source': 'cached',
                        'history_complete': False,
                        'collected_at': cache_collected_at,
                        'history_records': fallback[:50],
                        'history_summary': grouped,
                        'history_count': len(fallback),
                        'total_amount': total_amount,
                        'supplier_totals': supplier_totals,
                        'supplier': resolved_sup_name,
                        'item_name': fallback_item,
                        'period': period_info,
                        'can_resume': False,
                    }
                    if ranking_summary:
                        cached_out['ranking'] = ranking
                        cached_out['ranking_summary'] = ranking_summary
                    return cached_out
        return unavailable(
            'Tally purchase history complete verify nahi hui. Connector, supplier aur date range check karke dobara try karein; purchases na hone ka claim nahi kiya.',
            period=period_info,
        )

    supplier_scope = name(targets[0]) if (supplier is not None and len(targets) == 1) else None
    filter_records = [r for r in all_records if _item_matches(r.get('item') or '', resolved_item)]
    existing_vouchers = {str(r['voucher_id']) for r in all_records if r.get('voucher_id')}
    extra_actions, _ = await _load_db_history(
        db, company.id, supplier_scope, start.isoformat(), end.isoformat(),
        include_cache=False, existing_vouchers=existing_vouchers, item_filter=resolved_item,
    )
    if failed_suppliers:
        failed_norm = {normalized(s) for s in failed_suppliers}
        failed_fallback, _ = await _load_db_history(
            db, company.id, None, start.isoformat(), end.isoformat(),
            include_cache=True, existing_vouchers=existing_vouchers,
            item_filter=resolved_item, supplier_filter_set=failed_norm,
        )
        if failed_fallback:
            extra_actions = list(extra_actions) + [r for r in failed_fallback if str(r.get('voucher_id') or '') not in existing_vouchers]

    combined = list(filter_records) + list(extra_actions)
    combined.sort(key=lambda r: (r.get('entry_date', ''), r.get('voucher_id', '')), reverse=True)
    grouped = _summarize_records(combined)
    ranking_summary = _compute_purchase_rankings(combined, ranking)
    if ranking == 'top_qty':
        grouped.sort(key=lambda g: (-Decimal(str(g.get('quantity') or '0')), -Decimal(str(g.get('amount') or '0'))))
    elif ranking in ('top_spend', 'top_supplier'):
        grouped.sort(key=lambda g: (-Decimal(str(g.get('amount') or '0')), g.get('item', '').casefold()))
    total_amount, supplier_totals = _supplier_totals(grouped)
    history_complete = not partial_suppliers and not failed_suppliers and not truncated_note
    resp = _format_history_response(
        company_name=company.name,
        supplier_scope=supplier_scope,
        item_scope=resolved_item,
        start_iso=start.isoformat(),
        end_iso=end.isoformat(),
        default_window=default_window,
        data_source='live',
        history_complete=history_complete,
        records=combined,
        grouped=grouped,
        partial_suppliers=partial_suppliers,
        failed_suppliers=failed_suppliers,
        truncated_note=truncated_note,
        ranking_headline=ranking_summary['headline'] if ranking_summary else None,
    )
    out = {
        'response': resp,
        'status': 'completed',
        'response_kind': 'purchase_history',
        'company': company.name,
        'data_source': 'live',
        'history_complete': history_complete,
        'collected_at': collected_latest.isoformat() if collected_latest else sync.now().isoformat(),
        'history_records': combined[:50],
        'history_summary': grouped,
        'history_count': len(combined),
        'total_amount': total_amount,
        'supplier_totals': supplier_totals,
        'supplier': supplier_scope,
        'item_name': resolved_item,
        'period': period_info,
        'can_resume': False,
    }
    if ranking_summary:
        out['ranking'] = ranking
        out['ranking_summary'] = ranking_summary
    if partial_suppliers:
        out['partial_suppliers'] = partial_suppliers
    if failed_suppliers:
        out['failed_suppliers'] = failed_suppliers
    return out
