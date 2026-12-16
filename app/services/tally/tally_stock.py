"""Live multi-company stock. No embeddings, generated SQL or stock cache."""
import asyncio
import logging
import os
from datetime import datetime
from zoneinfo import ZoneInfo
from sqlalchemy import select
from app.models.tally import TallyReadCompany, TallyDevice
from app.services.tally.tally_connector import TallyError, local_operation, decimal
logger = logging.getLogger(__name__)

def read_timeout():
    try:return max(3,min(25,float(os.getenv('PHILIXA_STOCK_READ_TIMEOUT_SECONDS','8'))))
    except ValueError:return 8


async def read_complete_stock(company):
    """Fresh generation-bound read using the connector's paginated protocol.

    The legacy stock operation requires an item filter in deployed helpers.
    Full inventory belongs on the existing complete-snapshot protocol instead;
    capture_snapshot verifies every page hash, native identity and coverage.
    Each concurrent company read owns its database session. Nothing is published
    to the saved cache, so a failed capture cannot masquerade as a live answer.
    """
    from app.database.session import AsyncSessionLocal
    from app.services.tally.tally_sync import capture_snapshot
    expected=(company.organization_id, company.identity, company.name, company.device_id)
    async with AsyncSessionLocal() as reader:
        current=await reader.get(TallyReadCompany, company.id)
        if not current or not current.enabled or (
            current.organization_id,current.identity,current.name,current.device_id
        )!=expected:
            raise TallyError('Company/helper changed during stock read.')
        data=await capture_snapshot(reader,current)
        return dict(company=current.name,identity=data['identity'],as_of=data['as_of'],items=data['items'])


def validate_stock_data(data):
    if not isinstance(data, dict) or not isinstance(data.get('items'), list):
        raise TallyError('Invalid stock response.')
    for row in data['items']:
        if not isinstance(row, dict) or any(not isinstance(row.get(k), str) or len(row[k]) > 2000 for k in ('item', 'unit', 'raw_quantity')):
            raise TallyError('Invalid stock item.')
        if not row['item'] or row.get('limitation') not in (None, 'Compound/alternate unit: raw Tally quantity; no conversion or total.'):
            raise TallyError('Invalid stock item.')
        if row.get('quantity') is not None:
            if not isinstance(row['quantity'], str) or len(row['quantity']) > 100:
                raise TallyError('Invalid quantity.')
            decimal(row['quantity'])


async def transport(db, organization_id, device_id, operation, **parameters):
    if device_id:
        from app.services.tally.tally_bridge import request_job
        device = await db.get(TallyDevice, device_id)
        if not device or device.revoked or device.organization_id != organization_id:
            raise TallyError('Helper revoked/unavailable.')
        return await request_job(device, operation, **parameters)
    return await local_operation(operation, **parameters)


async def resolve_scope(db, principal, parsed):
    rows = list((await db.scalars(select(TallyReadCompany).where(
        TallyReadCompany.organization_id == principal.organization_id,
        TallyReadCompany.enabled.is_(True)).execution_options(populate_existing=True))).all())
    if principal.role not in ('owner', 'admin'):
        rows = [c for c in rows if principal.user_id in c.member_ids]
    if parsed.company_id:
        rows = [c for c in rows if c.id == parsed.company_id]
    elif parsed.company_query:
        query = parsed.company_query.strip().casefold()
        exact = [c for c in rows if query in [c.name.casefold(), *[a.casefold() for a in c.aliases]]]
        rows = exact or [c for c in rows if query in c.name.casefold()]
    return rows


def selection(parsed, **changes):
    fields = parsed.model_dump(mode='json', exclude={'intent'})
    fields.update(changes)
    return {'intent': 'stock_read', 'fields': fields}


async def read_stock(db, principal, parsed, scope=None):
    if parsed.unsupported_reason:
        return {'response': parsed.unsupported_reason}
    if parsed.godown:
        return {'response': 'Abhi company-wise stock supported hai. Godown-wise split is milestone mein available nahi hai.'}
    scope = await resolve_scope(db, principal, parsed) if scope is None else scope
    if not scope:
        return {'response': 'Permitted Tally company nahi mili. Owner/admin se company access approve karwayein.', 'connect_tally': True}
    if parsed.company_scope == 'named' and not parsed.company_query and not parsed.company_id:
        return {'response': 'Kaunsi company? Company ka naam bataiye.'}
    if parsed.company_query and not parsed.company_id and len(scope) > 1:
        return {'response': 'Kaunsi company? Naam ambiguous hai.', 'tally_choices': [
            {'name': c.name, 'command': selection(parsed, company_id=c.id)} for c in scope]}
    if not parsed.item_name:
        return {'response': 'Kis item ka stock chahiye? Item ka naam bataiye.'}
    all_stock=parsed.item_name=='*'
    stamp = datetime.now(ZoneInfo('Asia/Kolkata'))
    as_of = stamp.date().isoformat()
    semaphore = asyncio.Semaphore(3)
    async def read(company):
        async with semaphore:
            try:
                from app.services.tally.tally_bridge import request_job
                query_arg=None if all_stock else parsed.item_name
                if company.device_id and all_stock:
                    operation = read_complete_stock(company)
                else:
                    operation = request_job(devices[company.device_id], 'stock', company=company.name, identity=company.identity, as_of=as_of, item_query=query_arg) if company.device_id else local_operation('stock', company=company.name, identity=company.identity, as_of=as_of, item_query=query_arg)
                data = await asyncio.wait_for(operation, timeout=read_timeout())
                validate_stock_data(data)
                if data.get('identity') != company.identity or data.get('company') != company.name or data.get('as_of') != as_of:
                    raise TallyError('Helper response company/date mismatch.')
                query = parsed.item_name.strip().casefold()
                exact = [i for i in data['items'] if i['item'].casefold() == query]
                matches = data['items'] if all_stock else exact or [i for i in data['items'] if query in i['item'].casefold()]
                status = 'all' if all_stock else 'ok' if len(matches) == 1 else 'ambiguous' if matches else 'item_not_found'
                return {'company_id': company.id, 'company': company.name, 'status': status,
                        'items': matches, 'as_of': as_of, 'data_source':'live', 'read_at': datetime.now(ZoneInfo('Asia/Kolkata')).isoformat(timespec='seconds')}
            except (TallyError, TimeoutError, KeyError, TypeError, ValueError) as exc:
                reason = next((reason for reason in ('Helper offline', 'Tally closed', 'Setup needed', 'Company unavailable', 'timeout') if reason.casefold() in str(exc).casefold()), 'Read failed')
                if isinstance(exc, TimeoutError): reason = 'timeout'
                snapshot=snapshots.get(company.id)
                if snapshot:
                    query=parsed.item_name.strip().casefold()
                    exact=[i for i in snapshot.items if i['item'].casefold()==query]
                    matches=snapshot.items if all_stock else exact or [i for i in snapshot.items if query in i['item'].casefold()]
                    return {'company_id':company.id,'company':company.name,'status':'all' if all_stock else 'ok' if len(matches)==1 else 'ambiguous' if matches else 'item_not_found',
                            'items':matches,'data_source':'saved','last_synced_at':snapshot.collected_at.isoformat(),'as_of':snapshot.as_of,'reason':reason}
                return {'company_id': company.id, 'company': company.name, 'status': 'unavailable', 'reason': reason+'; saved stock available nahi', 'items': []}
    # Sequential DB access is resolved before reads; transport does no DB lookup during concurrency.
    devices = {}
    snapshots = {}
    from app.services.tally.tally_sync import saved_snapshot, stock_projection
    for c in scope:
        if c.device_id and c.device_id not in devices:
            devices[c.device_id] = await db.get(TallyDevice, c.device_id)
        try:
            snapshots[c.id]=await saved_snapshot(db,c)
        except TallyError:pass
    async def safe_read(c):
        if c.device_id:
            device = devices.get(c.device_id)
            if not device or device.revoked or device.organization_id != principal.organization_id:
                return {'company_id': c.id, 'company': c.name, 'status': 'unavailable', 'items': []}
        return await read(c)
    # Batches bound both tasks and Tally pressure, without truncating companies.
    results = []
    for start in range(0, len(scope), 10):
        results.extend(await asyncio.gather(*(safe_read(c) for c in scope[start:start+10])))
    # Revocation/replacement during a network read must not release accounting data.
    permitted = {c.id for c in await resolve_scope(db, principal, parsed)}
    for device in devices.values():
        if device:
            old_hash = device.credential_hash
            await db.refresh(device)
            if device.revoked or device.credential_hash != old_hash:
                permitted -= {c.id for c in scope if c.device_id == device.id}
    results = [r if r['company_id'] in permitted else {'company_id': r['company_id'], 'company': r['company'], 'status': 'unavailable', 'items': []} for r in results]
    companies={c.id:c for c in scope}
    for r in results:
        if r['status']=='ok':
            item=r['items'][0]
            r.update(await stock_projection(db,companies[r['company_id']],item['item'],item['quantity'],item['unit']))
    partial = any(r['status'] in ('unavailable', 'ambiguous') for r in results)
    has_saved=any(r.get('data_source')=='saved' for r in results)
    if partial:
        lines = ['Kuch companies ka live stock abhi verify nahi ho paya — jo verified data mila hai woh neeche hai:']
    elif has_saved:
        lines = ['Yeh raha aapka Tally stock (is mein last synced data bhi shaamil hai):']
    else:
        lines = ['Yeh raha aapka live Tally stock:']
    choices = []
    for r in results:
        if r['status']=='all':
            count_note = f" ({len(r['items'])} items)" if r['items'] else ''
            lines.append(f"\n**{r['company']}**{count_note}")
            for i in r['items']:
                qty = i['quantity'] if i['quantity'] is not None else i['raw_quantity']
                unit = i['unit'] if i['quantity'] is not None else ''
                lines.append(f"- {i['item']} — {qty} {unit}".strip())
            if not r['items']:lines.append('Is company mein koi stock item nahi mila.')
            if r.get('data_source')=='saved':lines.append(f"Last synced: {r['last_synced_at']} · {r['reason']}")
        elif r['status'] == 'ok':
            i = r['items'][0]
            qty = i['quantity'] if i['quantity'] is not None else i['raw_quantity']
            unit = i['unit'] if i['quantity'] is not None else ''
            lines.append(f"\n**{r['company']}**: {i['item']} — {qty} {unit}".strip())
            if i.get('limitation'): lines.append(i['limitation'])
            if r.get('data_source')=='saved':lines.append(f"Last synced: {r['last_synced_at']} · {r['reason']}")
            if r.get('sync_status')=='verification_pending':lines.append('Ek entry abhi verification mein hai, isliye sync ke baad ka expected stock abhi confirm nahi hai.')
            elif r.get('pending_quantity')!='0':
                lines.append(f"- Pending purchase: +{r['pending_quantity']} {i['unit']}")
                lines.append(f"- Sync ke baad expected stock: {r['expected_quantity']} {i['unit']}" if r['expected_quantity'] is not None else '- Sync ke baad expected total abhi calculate nahi ho paya (unit/configuration check karein).')
        elif r['status'] == 'ambiguous':
            lines.append(f"\n**{r['company']}**: Is naam se ek se zyada items mile — neeche se sahi item select karein.")
            choices.extend({'name': r['company'] + ' / ' + i['item'], 'command': selection(parsed, company_id=r['company_id'], item_name=i['item'])} for i in r['items'])
        else:
            lines.append(f"\n**{r['company']}**: " + ('Yeh stock item nahi mila.' if r['status'] == 'item_not_found' else r.get('reason','Company abhi unavailable hai') + ' — stock confirm nahi ho paya.'))
    if has_saved:
        lines.append('\nHar company ka sync time alag hai; alag companies ka combined total nahi joda gaya hai.')
    elif len(results) > 1:
        lines.append(f"\nSabhi quantities {as_of} ke live Tally read ke hisaab se hain (alag companies ka combined total nahi joda gaya hai).")
    else:
        lines.append(f"\nYeh live stock {as_of} tak ke Tally read ke hisaab se hai.")
    response = {'response': '\n'.join(lines), 'source': 'Tally saved/live read' if has_saved else 'Tally live read', 'data_source':'mixed' if has_saved and any(r.get('data_source')=='live' for r in results) else 'saved' if has_saved else 'live', 'stock_results': results,
                'coverage': {'requested': len(scope), 'checked': sum(r['status'] != 'unavailable' for r in results), 'partial': partial}, 'tally_choices': choices}
    response['coverage']['live_checked']=sum(r.get('data_source')=='live' for r in results)
    response['coverage']['saved_checked']=sum(r.get('data_source')=='saved' for r in results)
    logger.info('tally_stock requested=%d checked=%d partial=%s',len(scope),response['coverage']['checked'],partial)
    if len(results) == 1 and results[0]['status'] == 'ok':
        response['stock'] = {**results[0]['items'][0], 'read_at': results[0].get('read_at'), 'last_synced_at':results[0].get('last_synced_at')}
    return response
