"""Review-mode purchase agent. Models propose fields; existing compilers authorise writes."""
import copy,hashlib,json,re,secrets
from datetime import datetime
from typing import TypedDict
from zoneinfo import ZoneInfo
from fastapi import HTTPException
from sqlalchemy import select,text
from langgraph.graph import StateGraph,END
from app.models.purchase_agent import PurchaseChatReceipt
from app.models.tally import TallyAction
from app.services.purchase import purchase_draft_service as drafts, purchase_native_context as native
from app.services.tally import tally_sync as sync
from app.services.purchase import purchase_context
from app.services.tally.tally_connector import TallyError,name,value
from app.services.purchase.purchase_identity import normalized,exact_master,master_identity,master_fingerprint

def digest(data):return hashlib.sha256(json.dumps(data,sort_keys=True,default=str).encode()).hexdigest()

def apply_updates(content,updates):
    content=copy.deepcopy(content)
    for item in updates:
        path=item['path'];val=item['value']
        match=re.fullmatch(r'lines\.(\d{1,2})\.([a-z_]+)',path)
        if match:
            index=int(match[1])
            if index>len(content['lines']):raise HTTPException(422,'Line correction ambiguous; item names ke saath details dein.')
            if index==len(content['lines']):content['lines'].append({})
            content['lines'][index][match[2]]=val
        elif path.startswith('expected_taxes.'):
            content.setdefault('expected_taxes',None)
            if content['expected_taxes'] is None:content['expected_taxes']={}
            content['expected_taxes'][path.split('.')[1]]=val
        else:content[path]=val
    return drafts.DraftContent.model_validate(content).model_dump(mode='json')

async def resolve(db,principal,row,catalog):
    from app.services.purchase.purchase_memory_service import reusable_aliases
    aliases=await reusable_aliases(db,principal,row.company_id)
    c=copy.deepcopy(row.content);bindings=[];issues=[]
    targets=[('supplier','party_name',None,c.get('party_name'))]+[('item','item_name',i,v.get('item_name')) for i,v in enumerate(c['lines'])]
    for kind,key,index,label in targets:
        try:exact_master(catalog,kind,label);continue
        except TallyError:pass
        alias=aliases.get(kind+':'+normalized(label)) if label else None
        if alias:
            if index is None:c[key]=alias['target']
            else:c['lines'][index][key]=alias['target']
            bindings.append(dict(id=alias['id'],kind=kind,line_index=index,fingerprint=alias['fingerprint']))
        else:
            rows=catalog['ledgers' if kind=='supplier' else 'items']
            if kind=='supplier':rows=[v for v in rows if value(v,'PARENT')=='Sundry Creditors']
            exact_label=normalized(label)
            candidates=[name(v) for v in rows if exact_label and exact_label in normalized(name(v))] or [name(v) for v in rows]
            issues.append(dict(field='party_name' if index is None else f'{index}:item_name',kind='identity',
                message='Kis supplier se liya?' if kind=='supplier' else f'Item {index+1}: kaunsa Tally item?',choices=candidates[:8]))
    if c!=row.content:
        previous=await drafts.editable_action(db,row,row.revision)
        if previous and previous.status=='preview':previous.status='expired'
        row.content=c;row.action_id=None;row.revision+=1;row.updated_at=sync.now()
        replaced={(b['kind'],b.get('line_index')) for b in bindings}
        retained=[b for b in (row.extraction_metadata or {}).get('approved_aliases',[])
                  if (b['kind'],b.get('line_index')) not in replaced]
        row.extraction_metadata={**(row.extraction_metadata or {}),'approved_aliases':retained+bindings}
        drafts.record_event(db,row,'system:approved-memory','alias_reused',{'bindings':bindings})
        await db.commit()
        row=await drafts.scoped_draft(db,principal,row.id,lock=True)
    return row,issues

class AgentState(TypedDict,total=False):
    draft_id:str
    revision:int
    calls:list[str]
    context:dict
    issues:list[dict]
    proposal:dict

def step(state,tool,args):
    key=tool+':'+digest(args)
    if key in state.get('calls',[]) or len(state.get('calls',[]))>=6:raise HTTPException(409,'Task saved hai; tool limit reached. Refresh karke review karein.')
    return [*state.get('calls',[]),key]

async def identity_history(db,principal,row,catalog,identities):
    if identities and all(i['field']=='party_name' for i in identities):
        return await native.conversation_history(db,principal,row,catalog)
    if not identities:return await native.context(db,principal,row)
    return {'status':'needs_identity','suggestions':[]}

async def state(db,principal,draft_id,prefix=''):
    from app.services.purchase.purchase_conversation import frozen,prepare,gst_master_defaults
    from app.services.purchase.purchase_memory_service import catalog_for
    from app.database.session import AsyncSessionLocal
    from app.services.purchase.purchase_checkpoint import PurchaseSaver
    from app.models.tally import TallyConnection
    principal=frozen(principal)
    row=await drafts.scoped_draft(db,principal,draft_id,lock=True)
    await drafts.editable_action(db,row,row.revision)
    company=await drafts.company_for(db,principal,row.company_id)
    try:catalog=await catalog_for(db,company)
    except TallyError:
        await db.commit()
        return {'response':'Purchase saved hai. Tally masters sync karein; koi entry post nahi hui.',
            'draft_id':row.id,'gst_purchase_draft':{'id':row.id},'issues':[{'field':'context','message':'Masters missing'}]}
    row,identities=await resolve(db,principal,row,catalog)
    row,catalog,master_notes=await prepare(db,principal,row)
    content=copy.deepcopy(row.content);revision=row.revision
    cfg=await db.get(TallyConnection,principal.organization_id)
    purchase_ledger_name=cfg.purchase_ledger if cfg and cfg.company==company.name else None
    situation=(row.extraction_metadata or {}).get('purchase_situation',{})
    snapshot=await sync.saved_snapshot(db,company)
    snapshot_generation=snapshot.generation if snapshot else None
    await db.commit() # No draft row lock held while tools perform read-only network IO.
    # Only serializable domain evidence enters the checkpointer. db/principal stay in closures.
    async def masters_node(s):
        return {'calls':step(s,'resolve_masters',{'draft':draft_id,'revision':revision}),'issues':identities}
    async def history_node(s):
        result=await identity_history(db,principal,row,catalog,identities)
        return {'calls':step(s,'read_history',{'company':row.company_id,'content':content}),'context':result}
    async def validate_node(s):
        issues=list(s.get('issues',[]))
        identity_fields={v['field'] for v in issues}
        missing=purchase_context.pending_fields(content)
        for key in missing:
            if key in identity_fields:continue
            label=purchase_context.pending_labels(content)[missing.index(key)]
            issues.append({'field':key,'kind':'missing','message':label,'choices':[]})
        context=s['context']
        if not identities and context.get('status')!='ready':
            issues.append({'field':'context','kind':'context','message':context.get('reason') or 'Tally context sync pending','choices':[]})
        if not snapshot or not native.fresh(snapshot.collected_at):
            issues.append({'field':'masters','kind':'context','message':'Masters refresh pending','choices':[]})
        calls=step(s,'validate_draft',{'revision':revision,'context':context.get('evidence_version')})
        if not identities and content.get('invoice_number') and content.get('entry_date') and context.get('complete'):
            from app.services.purchase.purchase_identity import invoice_guard
            from app.services.purchase.purchase_memory_service import check_local,live_check
            calls=step({'calls':calls},'check_duplicate',{'company':company.id,'reference':content['invoice_number'],'date':content['entry_date']})
            try:
                guard=invoice_guard(company.id+':'+company.identity,catalog,content)
                await check_local(db,row,guard)
                await live_check(db,company,guard)
            except TallyError as exc:issues.append({'field':'duplicate','kind':'blocked','message':str(exc),'choices':[]})
        totals=drafts.draft_totals(content)
        if not content.get('tax_treatment') and totals['total'] and content.get('invoice_total') is not None:
            from decimal import Decimal
            taxes = sum((Decimal(str(v)) for v in (content.get('expected_taxes') or {}).values() if v is not None), Decimal(0))
            computed_total = Decimal(totals['total']) + taxes
            if Decimal(totals['total'])!=Decimal(str(content['invoice_total'])) and computed_total!=Decimal(str(content['invoice_total'])):
                issues.append({'field':'invoice_total','kind':'blocked','message':'Final total line amounts se match nahi hai.','choices':[]})
        return {'calls':calls,'issues':issues}
    async def proposal_node(s):
        evidence=s['context'];provenance=copy.deepcopy((row.extraction_metadata or {}).get('agent_provenance',{}))
        for index,line in enumerate(content['lines']):
            for key,val in line.items():
                if val is not None:
                    path=f'lines.{index}.{key}'
                    provenance.setdefault(path,dict(value=val,status='master' if key=='unit' else 'unresolved',source_type='tally_master' if key=='unit' else 'saved_draft',observed_at=row.updated_at.isoformat(),draft_revision=revision))
        totals=drafts.draft_totals(content)
        for key,val in content.items():
            if key!='lines' and val is not None:
                provenance.setdefault(key,dict(value=val,status='master' if key=='supplier_gstin' else 'unresolved',
                    source_type='tally_master' if key=='supplier_gstin' else 'saved_draft',observed_at=row.updated_at.isoformat(),draft_revision=revision))
        company_gst_enabled=not catalog.get('non_gst',True)
        company_state_code=None
        master_defaults=None
        stamp=content.get('entry_date') or (situation.get('received_on') or {}).get('value') or datetime.now(ZoneInfo('Asia/Kolkata')).date().isoformat()
        if company_gst_enabled:
            from app.services.tally import tally_gst_purchase as gst
            from app.services.tally.tally_connector import name as xml_name
            try:
                units=gst.gst_units(catalog)
                native_comp=next((r for r in catalog.get('companies',[]) if xml_name(r)==company.name),None)
                if native_comp is not None or units:
                    company_state_code=gst.gstin_state(gst.registration(units[0] if units else native_comp,stamp))
            except TallyError:
                company_state_code=None
            if (situation.get('rate_basis') or {}).get('value')!='no_gst_charged':
                defaults=gst_master_defaults(catalog,content,company.name,purchase_ledger_name,stamp)
                master_defaults={'supplier_gstin':defaults['supplier_gstin'],'lines':defaults['lines']}
        return {'calls':step(s,'prepare_proposal',{'revision':revision,'content':content}),
            'proposal':dict(company=company.name,company_id=company.id,content=content,revision=revision,
                company_gst_enabled=company_gst_enabled,company_state_code=company_state_code,
                master_defaults=master_defaults,
                totals={**totals,'source':'calculated','invoice_total':content.get('invoice_total')},provenance=provenance,
                evidence_version=digest([revision,content,evidence.get('evidence_version'),snapshot_generation]),
                can_prepare_preview=not s['issues'])}
    graph=StateGraph(AgentState)
    for key,fn in [('masters',masters_node),('history',history_node),('validate',validate_node),('proposal',proposal_node)]:graph.add_node(key,fn)
    graph.set_entry_point('masters');graph.add_edge('masters','history');graph.add_edge('history','validate');graph.add_edge('validate','proposal');graph.add_edge('proposal',END)
    # Checkpoints are isolated per principal/draft and request run. A run never replays posting.
    thread='purchase:'+digest([principal.organization_id,principal.user_id,row.id,revision,snapshot_generation])
    workflow=graph.compile(checkpointer=PurchaseSaver(AsyncSessionLocal))
    config={'configurable':{'thread_id':thread},'recursion_limit':8}
    checkpoint=await workflow.aget_state(config)
    result=await workflow.ainvoke(None if checkpoint.next else {'draft_id':row.id,'revision':revision,'calls':[]},
        config=config,durability='sync')
    current=await drafts.scoped_draft(db,principal,draft_id,lock=True)
    if current.revision!=revision:raise HTTPException(409,'Purchase details changed; current draft review karein.')
    issues=result['issues'];proposal=result['proposal'];context=result['context']
    if context.get('status')=='ready':
        fresh_context=await native.context(db,principal,current)
        if fresh_context.get('evidence_version')!=context.get('evidence_version'):
            raise HTTPException(409,'Tally context changed; current proposal dobara review karein.')
    identity=next((v for v in issues if v['kind']=='identity'),None)
    missing=[v['message'] for v in issues if v['kind']=='missing']
    blockers=[v['message'] for v in issues if v['kind']=='blocked']
    message=[prefix] if prefix else []

    supplier = (content.get('party_name') or '').strip()
    total = content.get('invoice_total')
    inv_num = content.get('invoice_number')
    entry_date = content.get('entry_date')
    lines = content.get('lines', [])

    from app.services.agent.task_agent_runtime import format_inr, format_qty, clean_item_name, format_bill_date
    tot_formatted = format_inr(total) if total else ''
    is_bill_doc = bool(row.document_id or inv_num)

    if identity:
        field = identity.get('field') or ''
        if field == 'party_name':
            meta = []
            if inv_num:
                meta.append(f"Invoice: #{inv_num}")
            if entry_date:
                f_date = format_bill_date(entry_date)
                if f_date:
                    meta.append(f"Date: {f_date}")
            if tot_formatted:
                meta.append(f"Total: {tot_formatted}")

            if is_bill_doc:
                header = f"Maine {supplier or 'supplier'} ka bill check kar liya hai:"
            elif supplier and supplier != 'Supplier':
                header = f"Maine {supplier} ki purchase details check kar li hain:"
            else:
                header = "Maine purchase details check kar li hain:"
            if meta:
                header += f"\n• {'  |  '.join(meta)}"
            message.append(header)

            if supplier and supplier != 'Supplier':
                message.append(f"Lekin Tally me supplier '{supplier}' ka Sundry Creditor ledger nahi mila.\nKya main Tally me naya ledger bana doon, ya neeche diye kisi existing supplier se map karein?")
            else:
                message.append("Lekin Tally me supplier ka Sundry Creditor ledger nahi mila. Kis supplier se map karna hai ya naya ledger banayein?")
        elif ':item_name' in field:
            missing_items = [v for v in issues if v.get('kind') == 'identity' and str(v.get('field', '')).endswith(':item_name')]

            raw_supplier = (((row.extraction_metadata or {}).get('field_evidence') or {}).get('party_name', {}).get('value')
                            or ((row.extraction_metadata or {}).get('source_evidence') or {}).get('supplier_name', {}).get('raw') or '').strip()
            if raw_supplier and supplier and raw_supplier.casefold() != supplier.casefold() and supplier != 'Supplier':
                sup_display = f"{raw_supplier} (Tally me mapped: {supplier})"
            else:
                sup_display = supplier or ('bill' if is_bill_doc else '')

            if is_bill_doc:
                header_lines = [f"Maine {sup_display or 'bill'} ka bill check kar liya hai:"]
            elif sup_display and sup_display != 'Supplier':
                header_lines = [f"Maine {sup_display} ki purchase details check kar li hain:"]
            else:
                header_lines = ["Maine purchase details check kar li hain:"]
            meta = []
            if inv_num:
                meta.append(f"Invoice: #{inv_num}")
            if entry_date:
                f_date = format_bill_date(entry_date)
                if f_date:
                    meta.append(f"Date: {f_date}")
            if tot_formatted:
                meta.append(f"Total: {tot_formatted}")
            if meta:
                header_lines.append(f"• {'  |  '.join(meta)}")
            header = "\n".join(header_lines)

            if len(missing_items) > 1:
                item_bullets = []
                for idx, mi in enumerate(missing_items[:6]):
                    try:
                        i = int(str(mi.get('field', '0')).split(':')[0])
                        l = lines[i] if i < len(lines) else {}
                    except (ValueError, IndexError):
                        l = {}
                    item_label = clean_item_name(l.get('item_name') or f"Item {idx + 1}")
                    q = l.get('quantity')
                    u = l.get('unit') or ''
                    q_formatted = format_qty(q, u)
                    r = l.get('rate')
                    r_formatted = format_inr(r) if r else ""
                    spec = []
                    if q_formatted:
                        spec.append(q_formatted)
                    if r_formatted:
                        spec.append(f"@ {r_formatted}")
                    spec_str = f" — {' '.join(spec)}" if spec else ""
                    item_bullets.append(f"  {idx + 1}. {item_label}{spec_str}")

                if len(missing_items) > 6:
                    item_bullets.append(f"  ...aur baaki {len(missing_items) - 6} items.")

                message.append(f"{header}\n\nTally me entry chadhane ke liye ye {len(missing_items)} items match nahi hue:\n\n" + "\n".join(item_bullets) + f"\n\nKya main Tally me ye {len(missing_items)} naye stock items bana doon, ya kisi existing item se map karna chahenge?")
            else:
                try:
                    idx = int(field.split(':')[0])
                    line = lines[idx] if idx < len(lines) else {}
                    item_name = clean_item_name(line.get('item_name') or f"Item {idx+1}")
                    qty = line.get('quantity')
                    unit = line.get('unit') or ''
                    q_formatted = format_qty(qty, unit)
                    rate = line.get('rate')
                    r_formatted = format_inr(rate) if rate else ""
                    spec = []
                    if q_formatted:
                        spec.append(q_formatted)
                    if r_formatted:
                        spec.append(f"@ {r_formatted}")
                    spec_str = f" — {' '.join(spec)}" if spec else ""
                    message.append(f"{header}\n\nTally me entry chadhane ke liye ye item match nahi hua:\n  1. {item_name}{spec_str}\n\nKya main Tally me ye stock item bana doon, ya kisi existing item se map karna chahenge?")
                except (ValueError, IndexError):
                    message.append(identity.get('message') or 'Item identity check karein.')
        else:
            message.append(identity.get('message') or 'Identity detail confirm karein.')
    elif blockers:
        message.append(f"{'Bill' if is_bill_doc else 'Purchase details'} me ek dikkat hai: {blockers[0]}")
    elif missing:
        fields={v['field'] for v in issues if v['kind']=='missing'}
        groups=[]
        if any(v.endswith(':quantity') for v in fields):groups.append('quantity')
        if any(v.endswith(':unit') for v in fields):groups.append('unit')
        if any(v.endswith(':rate') for v in fields):groups.append('rate')
        if fields & {'invoice_number','entry_date'}:groups.append('bill number/date')
        if 'invoice_total' in fields:groups.append('final total')
        if any(v in fields for v in ('supplier_gstin','place_of_supply','expected_taxes')) or any(v.endswith((':gst_rate',':hsn',':taxable_amount')) for v in fields):groups.append('bill ke tax details')
        message.append(f"{'Bill' if is_bill_doc else 'Purchase'} details me bas {', '.join(groups)} confirm karne hain. Kripya check karein.")
    else:
        message.append('Saari details match ho gayi hain. Preview check karke confirm karein taaki Tally me entry post ho sake.')
    available_units=[name(u) for u in catalog.get('units',[]) if name(u)][:30]
    response={'response':'\n'.join(message),'draft_id':row.id,'gst_purchase_draft':{'id':row.id},
        'purchase_assistant':{'draft_id':row.id,'revision':revision,'field':identity['field'] if identity else 'message','choices':identity['choices'] if identity else [],'available_units':available_units},
        'proposal':proposal,'issues':issues,'suggestions':context.get('suggestions',[]),'evidence_version':proposal['evidence_version'],
        'purchase_situation':(row.extraction_metadata or {}).get('purchase_situation',{}),
        'purchase_context':{**context,'native_history_status':context.get('history_status',context.get('status')),
        'native_history_reason':context.get('reason')},'purchase_details':master_notes}
    selection_masters=[]
    for label in identity['choices'] if identity else []:
        try:
            master=exact_master(catalog,'supplier' if identity['field']=='party_name' else 'item',label)
            selection_masters.append({'field':identity['field'],'value':label,'native_id':master_identity(master),'fingerprint':master_fingerprint(master)})
        except TallyError:continue # No stable identity means no model-free offer.
    response['selection_context']={'generation':snapshot_generation,'observed_at':snapshot.collected_at.isoformat() if snapshot else None,'masters':selection_masters}
    if identity and identity['field']=='party_name' and context.get('supplier_suggestion'):
        response['response']='\n'.join(message[:-1]+['Pichhli matching purchase mili. Is baar bhi wahi supplier/rate hain?'])
    from app.services.purchase.repeat_purchase import proposal as repeat_proposal
    repeat=repeat_proposal(content,context)
    if repeat:
        response['repeat_purchase']=repeat
        response['response']=f"Pichhli matching purchase se {repeat['supplier']} ka suggestion mila. Is baar bhi wahi supplier/rate? Quantity is nayi purchase ki rahegi; abhi entry nahi hui."
    await db.commit();return response

async def answer(db,principal,draft_id,request):
    from app.services.purchase.purchase_conversation import frozen
    from app.services.purchase import purchase_message
    principal=frozen(principal)
    if request.resume:return await state(db,principal,draft_id)
    row=await drafts.scoped_draft(db,principal,draft_id,lock=True)
    request_id=request.request_id
    if not request_id:raise HTTPException(422,'Request ID required; reload chat and retry.')
    key=digest([principal.organization_id,principal.user_id,draft_id,request_id])
    request_hash=digest(request.model_dump(mode='json'))
    receipt=await db.get(PurchaseChatReceipt,key)
    if receipt:
        if receipt.request_hash!=request_hash:raise HTTPException(409,'Request ID reused with different details.')
        await db.commit();return await state(db,principal,draft_id,prefix='Ye message pehle save ho chuka hai.')
    revision=request.expected_revision if request.expected_revision is not None else request.revision
    await drafts.editable_action(db,row,revision)
    if revision is None or row.revision!=revision:raise HTTPException(409,'Draft changed; review again.')
    content=copy.deepcopy(row.content);meta=copy.deepcopy(row.extraction_metadata or {})
    if request.accept_suggestions or request.prepare_preview:
        await db.commit();proposal=await state(db,principal,draft_id)
        if request.evidence_version!=proposal.get('evidence_version'):raise HTTPException(409,'Evidence changed; current proposal review karein.')
        row=await drafts.scoped_draft(db,principal,draft_id,lock=True)
        await drafts.editable_action(db,row,revision)
        if request.prepare_preview:
            if proposal['issues']:raise HTTPException(422,'Required details/context pending; preview abhi ready nahi.')
            result=await drafts.preview_draft(db,principal,row.id,drafts.DraftPreview(revision=row.revision))
            action=await db.get(TallyAction,result['preview']['token'])
            context=proposal['purchase_context']
            action.preconditions={**(action.preconditions or {}),'purchase_agent':dict(draft_id=row.id,revision=row.revision,
                cache_id=context.get('cache_id'),generation=context.get('generation'),rate_context=context.get('rate_context'))}
            db.add(PurchaseChatReceipt(id=key,draft_id=row.id,user_id=principal.user_id,request_hash=request_hash,response={'preview':action.token},created_at=sync.now()))
            await db.commit();return result
        updates=[]
        for suggestion in proposal['suggestions']:
            index,field=suggestion['field'].split(':')
            updates.append(dict(path=f'lines.{index}.{field}',value=suggestion['value'],quote='user accepted proposal',source=suggestion))
        if not updates:raise HTTPException(422,'No current suggestions to accept.')
    else:
        text_value=(request.message or request.answer or '').strip()
        if text_value.casefold() in ('pause','stop','baad mein','ruk ja'):
            await db.commit();return {'response':'Purchase draft saved hai.','purchase_resume':row.id,'gst_purchase_draft':{'id':row.id}}
        # Exact identity selections do not need another provider call.
        from app.services.purchase.purchase_memory_service import catalog_for
        catalog=await catalog_for(db,await drafts.company_for(db,principal,row.company_id))
        if request.field=='party_name' and any(name(v)==text_value and value(v,'PARENT')=='Sundry Creditors' for v in catalog['ledgers']):
            updates=[dict(path='party_name',value=text_value,quote=text_value)]
        elif re.fullmatch(r'\d+:item_name',request.field or '') and any(name(v)==text_value for v in catalog['items']):
            updates=[dict(path='lines.'+request.field.replace(':','.'),value=text_value,quote=text_value)]
        else:
            # Release row lock during model IO; reacquire and recheck revision afterwards.
            await db.commit()
            updates=await purchase_message.extract(text_value,{'content':content,'current_field':request.field})
            row=await drafts.scoped_draft(db,principal,draft_id,lock=True)
            await drafts.editable_action(db,row,revision)
            if row.revision!=revision:raise HTTPException(409,'Draft changed during understanding; message not replayed.')
            receipt=await db.get(PurchaseChatReceipt,key)
            if receipt:
                if receipt.request_hash!=request_hash:raise HTTPException(409,'Request ID conflict.')
                await db.commit();return await state(db,principal,draft_id)
    if not updates:raise HTTPException(422,'Koi clear purchase detail nahi mili; draft unchanged.')
    before=copy.deepcopy(content)
    try:content=apply_updates(content,updates)
    except Exception:raise HTTPException(422,'Details invalid/ambiguous; original draft retained.')
    previous=await drafts.editable_action(db,row,revision)
    if previous and previous.status=='preview':previous.status='expired'
    row.content=content;row.action_id=None;row.revision+=1;row.updated_at=sync.now()
    provenance=meta.get('agent_provenance',{})
    for update in updates:
        source=update.get('source')
        provenance[update['path']]=dict(value=update['value'],source_type='accepted_history' if source else 'user_message',
            source_id=source.get('source_id') if source else request_id,quote=update['quote'],status='explicit',
            observed_at=sync.now().isoformat(),draft_revision=row.revision,**({'historical_source':source} if source else {}))
    row.extraction_metadata={**meta,'agent_provenance':provenance}
    drafts.record_event(db,row,principal.user_id,'agent_message',{'request_id':request_id,'fields':[v['path'] for v in updates]})
    from app.services.purchase.bill_evaluation_service import record,changed_fields,flatten
    record(db,principal,'agent_message',{'request_id':request_id,'field_count':len(updates),'revision':row.revision},draft_id=row.id)
    changed=changed_fields(before,content);old_values=flatten(before)
    corrections=[path for path in changed if old_values.get(path) not in (None,'')]
    if corrections:record(db,principal,'correction',{'revision':row.revision,'count':len(corrections),'fields':corrections},draft_id=row.id)
    db.add(PurchaseChatReceipt(id=key,draft_id=row.id,user_id=principal.user_id,request_hash=request_hash,response={'revision':row.revision},created_at=sync.now()))
    await db.commit()
    return await state(db,principal,draft_id)
