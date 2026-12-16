"""One bounded semantic routing request through the shared Groq ledger."""
import asyncio
import json
import os
from typing import Literal, get_args
from urllib.parse import urlparse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from app.ai.provider import GroqProvider, _post_json, AIExtractionError
from app.ai import groq_gateway
from app.core.config import get_settings
from app.services.routing.intent_router import AnalyticsSpec, RouteDecision, ReportDate, TimePeriod, resolve_time_period, validate_evidence, VERSION
from app.services.purchase.purchase_message import Mention

from app.services.routing.assistant_capabilities import conversation_capabilities

from app.ai.prompts_intent_router import SYSTEM


class SupplierQuestion(BaseModel):
    model_config=ConfigDict(extra='forbid')
    data:Literal['purchases','profile','list']
    ranking:Literal['top_spend','top_qty','top_supplier','latest']|None=None
    quote:str=Field(min_length=1,max_length=250)


class WireRoute(BaseModel):
    model_config=ConfigDict(extra='forbid')
    intent: RouteDecision.model_fields['intent'].annotation | Literal['supplier_query']
    supplier_question:SupplierQuestion|None=None
    context_relation: RouteDecision.model_fields['relation'].annotation = 'standalone'
    document_draft_id: str | None = Field(default=None,pattern=r'^[a-f0-9]{32}$')
    document_fields: RouteDecision.model_fields['document_fields'].annotation = Field(default_factory=list,max_length=6)
    master_targets: RouteDecision.model_fields['master_targets'].annotation = Field(default_factory=list,max_length=2)
    restrictions: RouteDecision.model_fields['restrictions'].annotation = Field(default_factory=list,max_length=3)
    item_name: str | None = Field(default=None,max_length=200)
    party_name: str | None = Field(default=None,max_length=200)
    report: RouteDecision.model_fields['report'].annotation = None
    detail_level: RouteDecision.model_fields['detail_level'].annotation = None
    analytics: AnalyticsSpec | None = None
    explicit_fields: list[Mention] = Field(default_factory=list,max_length=100)
    time_period: TimePeriod | None = None
    clarification: str | None = Field(default=None,max_length=250)
    conversational_reply: str | None = Field(default=None,min_length=1,max_length=600)

    @field_validator('document_fields', 'master_targets', 'restrictions', 'explicit_fields', mode='before')
    @classmethod
    def _coerce_none_lists(cls, v):
        return [] if v is None else v

    @field_validator('context_relation', mode='before')
    @classmethod
    def _coerce_none_relation(cls, v):
        return 'standalone' if v is None else v


def resolve(wire,context,message=''):
    """Plumbing and authority are deterministic, not additional model guesses."""
    master_targets=list(dict.fromkeys(wire.master_targets))
    restrictions=list(dict.fromkeys(wire.restrictions))
    question=wire.supplier_question
    if wire.intent=='supplier_query':
        if question is None:
            if (context.get('last_read') or {}).get('intent')=='purchase_history_read' and wire.time_period:
                question=SupplierQuestion(data='purchases',quote=wire.time_period.quote)
            else:
                raise ValueError('Supplier data requirement missing')
        if question.data=='purchases':
            wire=wire.model_copy(update={'intent':'purchase_history_read'})
        elif question.data=='profile':
            if wire.party_name is None:
                return RouteDecision(intent='clarification',relation='unclear',handler='clarify',
                    clarification='Kis supplier ki contact ya balance details dekhni hain?',reason='supplier_query_target_unclear')
            wire=wire.model_copy(update={'intent':'supplier_read'})
        else:
            if wire.party_name is not None:
                return RouteDecision(intent='clarification',relation='unclear',handler='clarify',
                    clarification='Kya aap is supplier ki purchase history dekhna chahte hain ya supplier profile/list?',reason='supplier_query_target_unclear')
            wire=wire.model_copy(update={'intent':'supplier_read'})
    elif question is not None:raise ValueError('Unexpected supplier data requirement')
    if wire.intent!='master_creation':
        master_targets=[]
    if 'no_master_creation' in restrictions and wire.intent=='master_creation':
        raise ValueError('Master creation prohibited by restriction')
    if 'no_draft_mutation' in restrictions and wire.intent in ('purchase','bill_processing','master_creation','correction'):
        raise ValueError('Draft mutation prohibited by restriction')
    handlers={'help':'direct_reply','greeting':'direct_reply','smalltalk':'direct_reply','stock_read':'domain_read','purchase_history_read':'domain_read',
        'report_read':'domain_read','supplier_read':'domain_read','analytics_query':'domain_read','existing_read':'domain_read','purchase':'agent','compound':'agent',
        'bill_processing':'agent','master_creation':'domain_continuation','document_question':'domain_document','task_reply':'domain_continuation','correction':'domain_continuation',
        'unsupported':'clarify','clarification':'clarify'}
    handler=handlers[wire.intent]
    relation=wire.context_relation
    targets={d['id'] for source in context.get('attachment_index',[]) for d in source.get('drafts',[])}
    target=wire.document_draft_id or (next(iter(targets)) if len(targets)==1 else (context.get('draft_id') if not targets else None))
    valid_targets=set(targets)
    if context.get('draft_id'):valid_targets.add(context['draft_id'])
    if wire.intent=='master_creation':
        if relation=='unclear':
            return RouteDecision(intent='clarification',relation='unclear',handler='clarify',
                clarification='Kis saved bill ya purchase draft ke liye missing Tally masters prepare karun?',reason='master_creation_target_unclear')
        if relation=='continue_current':
            if not (context.get('can_continue') and context.get('task_id') and target and target==context.get('draft_id') and target in valid_targets):
                return RouteDecision(intent='clarification',relation='unclear',handler='clarify',
                    clarification='Kis saved bill ya purchase draft ke liye missing Tally masters prepare karun?',reason='master_creation_target_unclear')
            wire=wire.model_copy(update={'document_draft_id':target})
            handler='domain_continuation'
    if (wire.intent=='bill_processing' or (wire.intent=='purchase' and valid_targets)) and relation=='continue_current':
        if not (context.get('can_continue') and context.get('task_id') and target and target==context.get('draft_id') and target in valid_targets):
            return RouteDecision(intent='clarification',relation='unclear',handler='clarify',clarification='Kaunsa saved bill prepare karna hai? Current bill review se chunein.',reason='bill_action_target_unclear')
        wire=wire.model_copy(update={'intent':'bill_processing','document_draft_id':target})
        handler='domain_continuation'
    continuation=handler=='domain_continuation'
    # A related question is not a request to resume a mutation. Compile reads
    # as independently authorised handlers while preserving the model's relation
    # for audit. Exact document/party/item evidence is still validated below.
    if relation=='continue_current' and handler in ('domain_read','domain_document'):
        relation='switch_topic' if context.get('task_id') else 'standalone'
    if continuation and relation!='continue_current':raise ValueError('Continuation relation required')
    if not continuation and relation=='continue_current':raise ValueError('Unexpected continuation')
    if relation=='unclear':
        return RouteDecision(intent='clarification',relation='unclear',handler='clarify',
            clarification=wire.clarification or 'Kis bill ya saved task ki baat kar rahe hain?',reason='semantic_unclear')
    # The model chooses meaning (including whether this is a task answer). The
    # server compiles independent intents against actual task presence. A model's
    # standalone/switch label cannot bind or erase a candidate task. Preserve the
    # original label in the audit; mutation continuations remain strictly bound.
    if not continuation and relation in ('standalone','switch_topic'):
        relation='switch_topic' if context.get('task_id') else 'standalone'
    dump = wire.model_dump(exclude={'context_relation','document_draft_id','supplier_question','master_targets','restrictions','time_period'})
    report_dates = resolve_time_period(wire.time_period, today=context.get('today_date'), message=message) if wire.time_period is not None else []
    if wire.intent not in ('greeting','smalltalk','help','unsupported'):
        dump['conversational_reply'] = None
    if wire.intent not in ('supplier_read','purchase_history_read','report_read'):
        dump['party_name'] = None
    if wire.intent == 'supplier_read':
        if wire.party_name is not None or wire.item_name == '*' or (
            message and wire.item_name and wire.item_name.casefold() not in message.casefold()
        ):
            dump['item_name'] = None
    elif wire.intent == 'purchase_history_read':
        if wire.item_name == '*':
            dump['item_name'] = None
    elif wire.intent != 'stock_read':
        dump['item_name'] = None
    if wire.intent != 'report_read':
        dump['report'] = None
        dump['detail_level'] = None
    ranking = question.ranking if (wire.intent == 'purchase_history_read' and question is not None) else None
    if wire.intent != 'analytics_query':
        dump['analytics'] = None
    target_draft_id=wire.document_draft_id if (handler=='domain_document' or wire.intent in ('bill_processing','master_creation')) else None
    return RouteDecision(**dump,report_dates=report_dates,ranking=ranking,target_draft_id=target_draft_id,master_targets=master_targets,
        restrictions=restrictions,handler=handler,relation=relation,
        reported_context_relation=wire.context_relation,reason='semantic_'+wire.intent,
        target_task_id=context.get('task_id') if continuation else None)



class RoutingNotSent(Exception):
    pass


class RoutingOutputError(Exception):
    def __init__(self,diagnostic):
        self.diagnostic=diagnostic
        super().__init__('Invalid routing output')


_ready=False


def ready():return _ready


def _warm_sync():
    global _ready
    # Tokenizer construction and database pool setup belong at startup, not in
    # the first user's 8-second classification deadline. No inference request.
    groq_gateway.estimate({'model':'openai/gpt-oss-20b','messages':[],'max_completion_tokens':1024})
    from sqlalchemy import text
    with groq_gateway.engine().connect() as connection:connection.execute(text('SELECT 1'))
    _ready=True


async def warm():
    if not _ready:await asyncio.wait_for(asyncio.to_thread(_warm_sync),timeout=30)


def routing_schema():
    omitted = ('title', 'default', 'maxLength', 'minLength', 'maxItems', 'minItems', 'pattern')
    def _compact(node):
        if isinstance(node, list):
            return [_compact(v) for v in node]
        if isinstance(node, dict):
            return {k: _compact(v) for k, v in node.items() if k not in omitted}
        return node

    schema=_compact(WireRoute.model_json_schema())
    # External models choose subject and requested data, not an ambiguous pair
    # of supplier-profile versus supplier-history handler names. Legacy internal
    # decisions remain parseable for audit/replay, never generated by this wire.
    schema['properties']['intent']={'type':'string','enum':[
        v for v in get_args(RouteDecision.model_fields['intent'].annotation)
        if v not in ('supplier_read','purchase_history_read')]+['supplier_query']}
    schema['required']=list(schema['properties'])
    # Pydantic optional defaults do not make fields optional in strict wire JSON.
    for definition in schema.get('$defs',{}).values():
        if definition.get('type')=='object':definition['required']=list(definition['properties'])
    return schema


def payload(message,context):
    schema=routing_schema()
    return dict(model='openai/gpt-oss-20b',temperature=0,reasoning_effort='low',max_completion_tokens=1024,
        messages=[{'role':'system','content':SYSTEM},
                  {'role':'user','content':json.dumps({'product_capabilities':conversation_capabilities(),'context':context,'current_message':message},ensure_ascii=False)}],
        response_format={'type':'json_schema','json_schema':{'name':'intent_route','strict':True,'schema':schema}})


async def _classify_gemini(message, context, *, timeout_seconds=12):
    from app.ai.engine_manager import call_gemini_json
    user_json = json.dumps({'product_capabilities':conversation_capabilities(),'context':context,'current_message':message},ensure_ascii=False)
    content, usage = await call_gemini_json(SYSTEM, user_json, schema=routing_schema(), timeout_seconds=timeout_seconds)
    return content, {'usage': usage}


async def _classify_groq(message, context, route_id, settings):
    provider=GroqProvider(settings)
    key=settings.ai_api_key or settings.groq_api_key
    if not key or not groq_gateway.enabled() or urlparse(provider.base_url).hostname!='api.groq.com':
        raise RoutingNotSent('Configured shared Groq routing unavailable')
    if settings.ai_economy_model.replace('groq/','')!='openai/gpt-oss-20b':
        raise RoutingNotSent('Unexpected routing model')
    body=payload(message,context)
    if len(json.dumps(body))>40000:raise RoutingNotSent('Routing context too large; narrow task')
    try:
        with groq_gateway.context(task_id=route_id,route_version=VERSION):
            data=await asyncio.wait_for(asyncio.to_thread(_post_json,provider.base_url,body,
                {'Authorization':'Bearer '+key},timeout_seconds=7,max_attempts=1),timeout=8)
    except AIExtractionError as exc:
        if getattr(exc.__cause__,'code',None)==400 and 'json_validate_failed' in str(exc):
            raise RoutingOutputError([{'field':'provider_output','type':'json_validate_failed'}]) from None
        raise
    wire=data['choices'][0]
    if wire.get('finish_reason')!='stop' or wire['message'].get('refusal'):
        raise ValueError('Incomplete routing output')
    return wire['message']['content'], data


async def classify(message,context,route_id):
    if not ready():raise RoutingNotSent('Routing tokenizer/ledger is initializing')
    from app.ai.engine_manager import get_active_engine, EngineRequestError, EngineTimeout
    engine = await get_active_engine()
    settings=get_settings()
    failover_enabled = os.getenv('PHILIXA_CROSS_PROVIDER_FAILOVER', '1') == '1'

    if engine == "gemini":
        try:
            content, data = await _classify_gemini(message, context, timeout_seconds=15)
        except (EngineRequestError, EngineTimeout) as exc:
            failover_eligible = (
                isinstance(exc, EngineTimeout)
                or exc.status in (404, 429, 500, 502, 503, 504)
                or exc.code in ('provider_output_incomplete', 'provider_output_invalid', 'provider_transport_unavailable')
            )
            groq_ok = (failover_enabled and failover_eligible
                and bool(getattr(settings, 'ai_api_key', '') or getattr(settings, 'groq_api_key', ''))
                and groq_gateway.enabled())
            if not groq_ok:
                raise
            try:
                content, data = await _classify_groq(message, context, route_id, settings)
                data = {**data, 'usage': {**data.get('usage', {}), 'provider': 'groq', 'failover_from': 'gemini'}}
            except Exception:
                raise exc from None
    else:
        try:
            content, data = await _classify_groq(message, context, route_id, settings)
        except groq_gateway.QuotaDeferred as exc:
            can_failover = (failover_enabled
                and exc.reason in ('minute_quota', 'daily_quota', 'provider_unavailable', 'local_cap')
                and bool(getattr(settings, 'gemini_api_key', '')))
            if not can_failover:
                raise
            content, data = await _classify_gemini(message, context, timeout_seconds=12)
            data = {**data, 'usage': {**data.get('usage', {}), 'provider': 'gemini', 'failover_from': 'groq'}}
        except AIExtractionError as exc:
            status = getattr(exc.__cause__, 'code', None)
            can_failover = (failover_enabled
                and status in (400, 429, 500, 502, 503, 504)
                and bool(getattr(settings, 'gemini_api_key', '')))
            if not can_failover:
                raise
            content, data = await _classify_gemini(message, context, timeout_seconds=12)
            data = {**data, 'usage': {**data.get('usage', {}), 'provider': 'gemini', 'failover_from': 'groq'}}
    try:
        parsed=WireRoute.model_validate_json(content)
        if parsed.intent in ('supplier_read','purchase_history_read'):
            raise ValueError('Legacy supplier wire route')
        if parsed.supplier_question and parsed.supplier_question.quote.casefold() not in message.casefold():
            is_read_date_followup = (
                (context.get('last_read') or {}).get('intent') in ('purchase_history_read', 'supplier_read')
                and parsed.time_period is not None
            )
            if not is_read_date_followup:
                raise ValueError('Supplier question evidence missing')
        decision=resolve(parsed,context,message)
        validate_evidence(decision,message,context)
    except ValidationError as exc:
        diagnostics=[{'field':'.'.join(map(str,e['loc'])),'type':e['type']} for e in exc.errors()]
        # Contract reasons are server-owned constants; never log provider prose.
        allowed={'Unexpected document target','Illegal route combination','Unexpected document fields','Continuation relation mismatch','Unexpected accounting fields','Unexpected conversational reply','Unexpected master targets','Master creation prohibited by restriction','Draft mutation prohibited by restriction'}
        for error in exc.errors():
            reason=str((error.get('ctx') or {}).get('error',''))
            if reason in allowed:diagnostics.append({'field':'route_contract','type':reason.lower().replace(' ','_')})
        raise RoutingOutputError(diagnostics) from None
    except ValueError as exc:
        # Static invariant names only: no quoted source values or provider output.
        reasons={'Item query lacks message evidence':'item_query_ungrounded',
                 'Unlisted document draft':'document_target_unlisted',
                 'Current task cannot accept answers':'task_not_continuable',
                 'Message evidence missing.':'source_quote_missing',
                 'Unsupported extracted field.':'unsupported_update_path',
                 'Extracted name/reference missing from source.':'source_value_ungrounded',
                 'Continuation relation required':'continuation_relation_invalid',
                 'Unexpected continuation':'unexpected_continuation',
                 'Supplier data requirement missing':'supplier_data_missing',
                 'Unexpected supplier data requirement':'unexpected_supplier_data',
                 'Supplier question evidence missing':'supplier_question_ungrounded',
                 'Legacy supplier wire route':'legacy_supplier_wire_route',
                 'Master creation prohibited by restriction':'master_creation_prohibited',
                 'Draft mutation prohibited by restriction':'draft_mutation_prohibited',
                 'Unexpected master targets':'unexpected_master_targets',
                 'Unexpected ranking':'unexpected_ranking',
                 'Date evidence mismatch.':'date_evidence_mismatch',
                 'Invalid report range':'invalid_report_range',
                 'Requested report period unresolved':'report_period_unresolved',
                 'Supplier query lacks message evidence':'supplier_query_ungrounded',
                 'Unlisted task target':'task_target_unlisted',
                 'Correction needs current draft':'correction_draft_missing'}
        raise RoutingOutputError([{'field':'evidence','type':reasons.get(str(exc),'evidence_or_context_mismatch')}]) from None
    usage=data.get('usage',{})
    if parsed.supplier_question:
        # Audit model-selected data separately from the compiled handler. No
        # source text/party label is added to the shared usage/quota ledger.
        usage={**usage,'route_contract':{'subject':'supplier',
            'requested_data':parsed.supplier_question.data,'has_explicit_party':bool(parsed.party_name)}}
    return decision,usage
