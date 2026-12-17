"""Pure routing contracts/fast paths. No domain execution or permissions here."""
import calendar
import difflib
import re
from datetime import date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from app.services.purchase.purchase_message import Mention, MessageFields, grounded

VERSION = 'intent-router-v3.9'


class TimePeriod(BaseModel):
    model_config=ConfigDict(extra='forbid')
    kind: Literal[
        'today', 'yesterday', 'this_week', 'last_week',
        'current_month', 'previous_month', 'last_n_days',
        'current_year', 'previous_year', 'current_fy', 'previous_fy',
        'named_month', 'explicit_range',
    ]
    days: int | None = Field(default=None,ge=1,le=366)
    month: int | None = Field(default=None,ge=1,le=12)
    year: int | None = Field(default=None,ge=2000,le=2100)
    from_date: str | None = Field(default=None,max_length=40)
    to_date: str | None = Field(default=None,max_length=40)
    quote: str = Field(min_length=1,max_length=100)


class ReportDate(BaseModel):
    model_config=ConfigDict(extra='forbid')
    field: Literal['from_date','to_date','as_of']
    value: str = Field(pattern=r'^\d{4}-\d{2}-\d{2}$')
    quote: str = Field(min_length=1,max_length=100)


class AnalyticsSpec(BaseModel):
    model_config = ConfigDict(extra='forbid')
    op: Literal['query', 'patch'] = 'query'
    dataset: Literal['purchase_items', 'sales_items', 'vouchers', 'ledger_balances', 'stock_balances', 'bills_outstanding', 'company_profile'] | None = None
    metrics: list[Literal['total_spend', 'total_sales', 'total_amount', 'total_qty', 'avg_rate', 'total_discount', 'voucher_count', 'net_tax_amount', 'closing_balance', 'closing_qty', 'closing_value', 'overdue_amount']] = Field(default_factory=list, max_length=6)
    dimensions: list[Literal['item_name', 'party_name', 'voucher_type', 'voucher_date', 'month', 'gst_rate', 'ledger_group', 'parent_group', 'hsn_code', 'bill_ref', 'unit', 'gstin', 'state', 'gst_registration_type', 'is_gst_on', 'books_from']] = Field(default_factory=list, max_length=4)
    parties: list[str] = Field(default_factory=list, max_length=10)
    items: list[str] = Field(default_factory=list, max_length=10)
    ledger_group: str | None = Field(default=None, max_length=120)
    party_role: Literal['supplier', 'customer'] | None = None
    order_by: str | None = Field(default=None, max_length=40)
    order_dir: Literal['asc', 'desc'] | None = None
    limit: int | None = Field(default=None, ge=1, le=100)
    clear_filters: bool = False
    clear_period: bool = False

    @field_validator('metrics', 'dimensions', 'parties', 'items', mode='before')
    @classmethod
    def _coerce_none_lists(cls, v):
        return [] if v is None else v

    @field_validator('clear_filters', 'clear_period', mode='before')
    @classmethod
    def _coerce_none_bools(cls, v):
        return False if v is None else v


class RouteDecision(BaseModel):
    model_config=ConfigDict(extra='forbid')
    intent: Literal['help','greeting','smalltalk','stock_read','report_read','existing_read','purchase','bill_processing','master_creation','document_question',
                    'task_reply','correction','unsupported','clarification','compound','supplier_read','purchase_history_read','analytics_query']
    relation: Literal['standalone','continue_current','switch_topic','unclear']
    handler: Literal['direct_reply','domain_read','domain_continuation','domain_document','agent','clarify']
    reported_context_relation: Literal['standalone','continue_current','switch_topic','unclear'] | None = None
    target_task_id: str | None = Field(default=None,pattern=r'^[a-f0-9]{32}$')
    target_draft_id: str | None = Field(default=None,pattern=r'^[a-f0-9]{32}$')
    master_targets: list[Literal['supplier','items']] = Field(default_factory=list,max_length=2)
    restrictions: list[Literal['no_master_creation','no_posting','no_draft_mutation']] = Field(default_factory=list,max_length=3)
    document_fields: list[Literal['party_name','invoice_number','entry_date','invoice_total','lines','expected_taxes']] = Field(default_factory=list,max_length=6)
    item_name: str | None = Field(default=None,max_length=200)
    party_name: str | None = Field(default=None,max_length=200)
    report: Literal[
        'get_ledgers', 'get_stock_items', 'get_vouchers', 'get_company_info',
        'get_profit_and_loss', 'get_balance_sheet', 'get_trial_balance',
        'get_groups', 'get_voucher_types', 'get_cost_centres', 'get_stock_summary',
        'get_bills_receivable', 'get_bills_payable', 'get_cash_flow', 'get_funds_flow',
        'get_ratio_analysis', 'get_sales_register', 'get_purchase_register',
        'get_journal_register', 'get_payment_register', 'get_receipts_and_payments',
        'get_reorder_status', 'get_vat_liability_summary', 'get_gst_liability_summary',
        'get_ledger_vouchers', 'get_health_check',
    ] | None = None
    detail_level: Literal['summary','item_wise'] | None = None
    ranking: Literal['top_spend','top_qty','top_supplier','latest'] | None = None
    analytics: AnalyticsSpec | None = None
    explicit_fields: list[Mention] = Field(default_factory=list,max_length=100)
    report_dates: list[ReportDate] = Field(default_factory=list,max_length=3)
    clarification: str | None = Field(default=None,max_length=250)
    conversational_reply: str | None = Field(default=None, min_length=1, max_length=600)
    reason: str = Field(max_length=100)

    @model_validator(mode='after')
    def valid_route(self):
        self.master_targets = list(dict.fromkeys(self.master_targets))
        self.restrictions = list(dict.fromkeys(self.restrictions))
        if self.conversational_reply is not None:
            if self.intent not in ('greeting','smalltalk','help','unsupported') or not self.conversational_reply.strip():
                raise ValueError('Unexpected conversational reply')
        if self.intent in ('smalltalk','help') and not self.conversational_reply:
            raise ValueError('Conversational reply required')
        legal={'help':{'direct_reply'},'greeting':{'direct_reply'},'smalltalk':{'direct_reply'},
               'stock_read':{'domain_read','clarify'},'report_read':{'domain_read','clarify'},
               'supplier_read':{'domain_read','clarify'},'purchase_history_read':{'domain_read','clarify'},
               'analytics_query':{'domain_read','clarify'},
               'existing_read':{'domain_read'},
               'purchase':{'agent','clarify'},'bill_processing':{'agent','domain_continuation','clarify'},
               'master_creation':{'domain_continuation','clarify'},
               'document_question':{'domain_document','clarify'},
               'task_reply':{'domain_continuation','clarify'},'correction':{'domain_continuation','clarify'},
               'unsupported':{'clarify'},'clarification':{'clarify'},'compound':{'agent','clarify'}}
        if self.handler not in legal[self.intent]:raise ValueError('Illegal route combination')
        if self.master_targets and self.intent!='master_creation':raise ValueError('Unexpected master targets')
        if 'no_master_creation' in self.restrictions and self.intent=='master_creation':
            raise ValueError('Master creation prohibited by restriction')
        if 'no_draft_mutation' in self.restrictions and self.intent in ('purchase','bill_processing','master_creation','correction'):
            raise ValueError('Draft mutation prohibited by restriction')
        if self.item_name and self.intent not in ('stock_read','supplier_read','purchase_history_read'):raise ValueError('Unexpected item name')
        if self.party_name and self.intent not in ('supplier_read','purchase_history_read','report_read'):raise ValueError('Unexpected party name')
        if self.detail_level and self.intent!='report_read':raise ValueError('Unexpected detail level')
        if self.ranking and self.intent!='purchase_history_read':raise ValueError('Unexpected ranking')
        if self.analytics and self.intent!='analytics_query':raise ValueError('Unexpected analytics spec')
        if self.target_draft_id and self.handler!='domain_document' and not (self.intent in ('bill_processing','master_creation') and self.handler=='domain_continuation'):raise ValueError('Unexpected document target')
        if self.document_fields and self.intent!='document_question':raise ValueError('Unexpected document fields')
        if self.handler=='domain_document' and not self.document_fields:raise ValueError('Document fields required')
        continuation=self.handler=='domain_continuation'
        if continuation != (self.relation=='continue_current'):
            raise ValueError('Continuation relation mismatch')
        if continuation and not self.target_task_id:raise ValueError('Missing continuation task')
        if not continuation and self.target_task_id:raise ValueError('Unexpected task target')
        if self.handler=='domain_read' and self.intent=='report_read' and not self.report:
            raise ValueError('Missing report')
        if self.explicit_fields and self.intent not in ('purchase','correction','task_reply'):
            raise ValueError('Unexpected accounting fields')
        if self.report_dates and self.intent not in ('report_read','purchase_history_read','analytics_query'):raise ValueError('Unexpected report dates')
        if len({d.field for d in self.report_dates})!=len(self.report_dates):raise ValueError('Duplicate report date')
        return self


def _extract_explicit_dates(quote: str) -> set[date]:
    """Parse explicit calendar dates from a verbatim user quote without relative-phrase tables."""
    from app.services.ocr.invoice_extraction import parse_date

    found: set[date] = set()
    for token in re.findall(r'(?<!\d)(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{4})(?!\d)', quote):
        parsed = parse_date(token)
        if parsed is not None:
            found.add(parsed)
    for part in re.split(r'\s+(?:se|to|and|tak|till|until|from|since)\s+', quote, flags=re.I):
        parsed = parse_date(part.strip('.,?! '))
        if parsed is not None:
            found.add(parsed)
    whole = parse_date(quote.strip('.,?! '))
    if whole is not None:
        found.add(whole)
    return found


def resolve_time_period(tp: TimePeriod, *, today=None, message: str = '') -> list[ReportDate]:
    """Resolve a semantic TimePeriod token into deterministic Asia/Kolkata ReportDate bounds."""
    quote = (tp.quote or '').strip()
    if not quote or (message and quote.casefold() not in message.casefold()):
        raise ValueError('Message evidence missing.')
    ref_today = today if isinstance(today, date) else (
        date.fromisoformat(today) if isinstance(today, str) and today else datetime.now(ZoneInfo('Asia/Kolkata')).date()
    )
    kind = tp.kind
    start: date | None = None
    end: date | None = None

    if kind == 'today':
        start = end = ref_today
    elif kind == 'yesterday':
        start = end = ref_today - timedelta(days=1)
    elif kind == 'this_week':
        start = ref_today - timedelta(days=ref_today.weekday())
        end = ref_today
    elif kind == 'last_week':
        end = ref_today - timedelta(days=ref_today.weekday() + 1)
        start = end - timedelta(days=6)
    elif kind == 'current_month':
        start = ref_today.replace(day=1)
        end = ref_today
    elif kind == 'previous_month':
        end = ref_today.replace(day=1) - timedelta(days=1)
        start = end.replace(day=1)
    elif kind == 'last_n_days':
        if tp.days is None or tp.days < 1 or tp.days > 366:
            raise ValueError('Date evidence mismatch.')
        if message and str(tp.days) not in message:
            raise ValueError('Date evidence mismatch.')
        start = ref_today - timedelta(days=tp.days)
        end = ref_today
    elif kind == 'current_year':
        start = date(ref_today.year, 1, 1)
        end = ref_today
    elif kind == 'previous_year':
        start = date(ref_today.year - 1, 1, 1)
        end = date(ref_today.year - 1, 12, 31)
    elif kind == 'current_fy':
        fy_year = ref_today.year if ref_today.month >= 4 else ref_today.year - 1
        start = date(fy_year, 4, 1)
        end = ref_today
    elif kind == 'previous_fy':
        fy_year = (ref_today.year if ref_today.month >= 4 else ref_today.year - 1) - 1
        start = date(fy_year, 4, 1)
        end = date(fy_year + 1, 3, 31)
    elif kind == 'named_month':
        if tp.month is None:
            raise ValueError('Date evidence mismatch.')
        y = tp.year if tp.year is not None else (ref_today.year if tp.month <= ref_today.month else ref_today.year - 1)
        start = date(y, tp.month, 1)
        m_end = date(y, tp.month, calendar.monthrange(y, tp.month)[1])
        end = min(m_end, ref_today) if (y == ref_today.year and tp.month == ref_today.month) else m_end
    elif kind == 'explicit_range':
        if not tp.from_date and not tp.to_date:
            raise ValueError('Date evidence mismatch.')
        from app.services.ocr.invoice_extraction import parse_date
        start = parse_date(tp.from_date) if tp.from_date else None
        end = parse_date(tp.to_date) if tp.to_date else None
        if (tp.from_date and start is None) or (tp.to_date and end is None):
            raise ValueError('Date evidence mismatch.')
        if start and end and start > end:
            raise ValueError('Invalid report range')
        if message:
            explicit_dates = _extract_explicit_dates(quote)
            for bound in (start, end):
                if bound is not None and bound not in explicit_dates:
                    raise ValueError('Date evidence mismatch.')

    out: list[ReportDate] = []
    if start is not None:
        out.append(ReportDate(field='from_date', value=start.isoformat(), quote=quote))
    if end is not None:
        out.append(ReportDate(field='to_date', value=end.isoformat(), quote=quote))
    return out


def validate_report_dates(message, report_dates, *, today=None):
    """Structural & quote-presence verification for server-resolved report_dates."""
    dates = {}
    for item in report_dates:
        quote = (item.quote or '').strip()
        if not quote or quote.casefold() not in message.casefold():
            raise ValueError('Message evidence missing.')
        try:
            date.fromisoformat(item.value)
        except ValueError:
            raise ValueError('Date evidence mismatch.') from None
        dates[item.field] = item.value
    if dates.get('from_date', '') > dates.get('to_date', '9999'):
        raise ValueError('Invalid report range')
    return dates


def _term_in_message(term: str, message: str) -> bool:
    """Accept exact substring or tight per-word typo match without allowing ungrounded hallucinations."""
    t_low = term.casefold().strip()
    m_low = message.casefold()
    if not t_low:
        return False
    if t_low in m_low:
        return True
    t_words = re.findall(r'[a-z0-9]+', t_low)
    m_words = re.findall(r'[a-z0-9]+', m_low)
    if not t_words or not m_words:
        return False
    for tw in t_words:
        if len(tw) <= 2:
            if tw not in m_words:
                return False
            continue
        if not any(
            len(mw) >= 3
            and tw[0] == mw[0]
            and abs(len(mw) - len(tw)) <= 2
            and difflib.SequenceMatcher(None, tw, mw).ratio() >= 0.78
            for mw in m_words
        ):
            return False
    return True


def _group_in_message(group_term: str, message: str) -> bool:
    if _term_in_message(group_term, message):
        return True
    g_words = re.findall(r'[a-z0-9]+', group_term.casefold())
    m_words = re.findall(r'[a-z0-9]+', message.casefold())
    if not g_words or not m_words:
        return False
    for gw in g_words:
        if len(gw) < 3:
            continue
        if any(
            len(mw) >= 3
            and (
                mw[:3] == gw[:3]
                or difflib.SequenceMatcher(None, gw, mw).ratio() >= 0.60
            )
            for mw in m_words
        ):
            return True
    return False


def validate_evidence(decision, message, context):
    if decision.handler=='domain_document' or (decision.intent in ('bill_processing','master_creation') and decision.target_draft_id):
        candidates=[d for source in context.get('attachment_index',[]) for d in source.get('drafts',[])]
        if context.get('draft_id'):candidates.append({'id':context['draft_id']})
        if decision.target_draft_id and decision.target_draft_id not in {d['id'] for d in candidates}:
            raise ValueError('Unlisted document draft')
    if decision.target_task_id and decision.target_task_id != context.get('task_id'):
        raise ValueError('Unlisted task target')
    if decision.handler=='domain_continuation' and not context.get('can_continue'):
        raise ValueError('Current task cannot accept answers')
    if decision.intent=='correction' and not context.get('draft_id'):
        raise ValueError('Correction needs current draft')
    last_read = context.get('last_read') or {}
    if decision.item_name and decision.item_name!='*':
        in_msg = _term_in_message(decision.item_name, message)
        in_ctx = (last_read.get('item_name') or '').casefold() == decision.item_name.casefold()
        if not (in_msg or in_ctx):
            raise ValueError('Item query lacks message evidence')
    if decision.party_name:
        in_msg = _term_in_message(decision.party_name, message)
        in_ctx = (last_read.get('party_name') or '').casefold() == decision.party_name.casefold()
        if not (in_msg or in_ctx):
            raise ValueError('Supplier query lacks message evidence')
    if decision.analytics:
        prior_sem = last_read.get('semantic_query') or {}
        prior_terms = set()
        for pf in prior_sem.get('filters') or []:
            if pf.get('value'):
                prior_terms.add(str(pf['value']).casefold())
            for pv in pf.get('values') or []:
                prior_terms.add(str(pv).casefold())
        for term in (*decision.analytics.parties, *decision.analytics.items):
            if term and not (_term_in_message(term, message) or term.casefold() in prior_terms):
                raise ValueError('Analytics entity lacks message evidence')
        if decision.analytics.ledger_group:
            lg = decision.analytics.ledger_group
            if not (_group_in_message(lg, message) or lg.casefold() in prior_terms):
                raise ValueError('Analytics group lacks message evidence')
    if decision.explicit_fields:
        grounded(message,MessageFields(updates=decision.explicit_fields,unsupported_reason=None))
    dates = validate_report_dates(message, decision.report_dates, today=context.get('today_date'))
    if decision.intent in ('report_read','purchase_history_read') and decision.handler=='domain_read':
        temporal=re.search(r'\b(?:today|yesterday|month|year|week|between|since|quarter|aaj|kal|mahine|mahina|hafte|hafta|saal|pichhle|pichle|pichhla|pichla|iss?\s+(?:mahin[ae]|haft[ae]|saal|fy)|(?:this|last|current|previous)\s+(?:month|week|year|fy|quarter)|january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\b|\b(?:last|past|pichhle|pichle)\s+\d{1,3}\s*(?:days?|din)\b|\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}|आज|कल|महीन|माह|सप्ताह|हफ्त|साल|दिन|पिछल',message,re.I)
        if temporal and not dates:raise ValueError('Requested report period unresolved')
    return decision


def fast_route(message,context,*,selection=False,refresh=False):
    if selection or refresh:
        if not context.get('task_id') or not context.get('can_continue'):return None
        return RouteDecision(intent='task_reply',relation='continue_current',handler='domain_continuation',
                             target_task_id=context['task_id'],reason='typed_control')
    text=message.strip().casefold().rstrip('?!.।').strip()
    if text in {'hi','hii','hello','hey','hyy','namaste','नमस्ते'}:
        return RouteDecision(intent='greeting',relation='switch_topic' if context.get('task_id') else 'standalone',handler='direct_reply',reason='greeting')
    # All free-form stock, supplier, history, and purchase queries defer to
    # the semantic classifier.
    if context.get('can_continue') and context.get('focused'):
        choices=context.get('choices',[])
        matches=[v for v in choices if text==v.casefold()]
        if len(matches)==1:
            return RouteDecision(intent='task_reply',relation='continue_current',handler='domain_continuation',
                                 target_task_id=context['task_id'],reason='exact_current_offer')
        pending=re.fullmatch(r'(\d{1,2}):(rate|quantity)',context.get('pending_field') or '')
        if pending and context.get('draft_id') and re.fullmatch(r'\d+(?:\.\d+)?',text):
            return RouteDecision(intent='task_reply',relation='continue_current',handler='domain_continuation',
                target_task_id=context['task_id'],reason='typed_numeric_answer',explicit_fields=[Mention(
                    path=f'lines.{pending[1]}.{pending[2]}',value=text,quote=message.strip())])
        if context.get('draft_id'):
            from app.services.purchase.purchase_situation import extract as situation_facts
            if text in {'pata nahi','pata nhi','nahi pata','nhi pata','malum nahi','maloom nahi',"i don't know",'dont know','पता नहीं','पता नही'} or situation_facts(message):
                return RouteDecision(intent='task_reply',relation='continue_current',handler='domain_continuation',
                    target_task_id=context['task_id'],reason='purchase_situation_reply')
    if text in {'haan','han','yes','done','ok','okay','iska','जी','हाँ'}:
        return RouteDecision(intent='clarification',relation='standalone',handler='clarify',
            clarification='Kis saved task ya detail ke liye keh rahe hain? Current review se option chunein.',reason='ambiguous_acknowledgement')
    return None


def first_step(decision,context):
    """Only grounded draft operations; model cannot seed arbitrary tools/writes."""
    target_draft=decision.target_draft_id or context.get('draft_id')
    if decision.intent=='master_creation' and decision.handler=='domain_continuation' and target_draft and 'no_master_creation' not in decision.restrictions and 'no_draft_mutation' not in decision.restrictions:
        return {'kind':'tool','tool':'create_tally_masters',
                'arguments':{'draft_id':target_draft,
                             'create_supplier':(not decision.master_targets) or ('supplier' in decision.master_targets),
                             'create_items':(not decision.master_targets) or ('items' in decision.master_targets)},
                'summary':'Missing Tally masters ka preview prepare kar rahi hoon.'}
    if decision.intent=='bill_processing' and (decision.handler=='domain_continuation' or decision.handler=='agent') and target_draft and 'no_draft_mutation' not in decision.restrictions:
        return {'kind':'tool','tool':'purchase_context','arguments':{'draft_id':target_draft},'summary':'Saved bill ki purchase validation check kar rahi hoon.'}
    if not decision.explicit_fields:return None
    if decision.intent=='purchase' and context.get('company_id'):
        return {'kind':'tool','tool':'create_purchase_draft','arguments':{'message_index':0,
                'updates':[u.model_dump() for u in decision.explicit_fields]},'summary':'Purchase details se draft bana rahi hoon.'}
    if decision.handler=='domain_continuation' and context.get('draft_id'):
        return {'kind':'tool','tool':'apply_user_message','arguments':{'draft_id':context['draft_id'],
            'revision':context['draft_revision'],'message_index':context['message_count'],
            'updates':[u.model_dump() for u in decision.explicit_fields]},'summary':'Correction save kar rahi hoon.'}
    return None
