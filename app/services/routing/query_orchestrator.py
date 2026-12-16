"""Governed SemanticQuery planner, multi-turn AST patcher, and Hinglish analytical response builder."""
from __future__ import annotations

import asyncio
from decimal import Decimal
import json
import os
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.ai import groq_gateway
from app.ai.provider import GroqProvider, _post_json
from app.core.config import get_settings
from app.services.purchase import purchase_draft_service as drafts
from app.services.routing.intent_router import AnalyticsSpec, _term_in_message
from app.services.tally.semantic_query import (
    CURRENCY_METRICS,
    DATASET_SPECS,
    QTY_METRICS,
    QueryPatch,
    SemanticFilter,
    SemanticQuery,
    apply_query_patch,
    execute_semantic_query,
    resolve_query_dates,
)
from app.services.tally.supplier_purchase_read import _fmt_inr

ANALYTICS_SYSTEM = """Compile CURRENT Tally accounting question into SemanticQuery JSON (or QueryPatch if follow-up to prior_query). Never write SQL or compute calendar dates.
Datasets & rules:
- purchase_items: historical purchases (`total_spend`,`total_qty`,`avg_rate`,`total_discount`,`voucher_count`,`net_tax_amount`); dims (`item_name`,`party_name`,`month`,`gst_rate`,`hsn_code`,`parent_group`,`unit`).
- sales_items: historical sales (`total_sales`,`total_qty`,`avg_rate`,`total_discount`,`voucher_count`,`net_tax_amount`); same dims.
- vouchers: voucher headers (`total_amount`,`total_spend`,`total_sales`,`voucher_count`); dims (`party_name`,`voucher_type`,`month`). Use for voucher-type summaries or overall voucher counts/totals.
- ledger_balances: ledger master balances (`closing_balance`,`voucher_count`); dims (`party_name`,`parent_group`,`ledger_group`); filters (`party_name`,`parent_group`,`ledger_group`,`is_supplier`='true',`is_customer`='true'). Use "suppliers" -> is_supplier='true', "customers" -> is_customer='true'.
- stock_balances: current closing stock & valuation (`closing_qty`,`closing_value`,`voucher_count`); dims (`item_name`,`parent_group`,`hsn_code`,`gst_rate`,`unit`).
- bills_outstanding: bill-wise ledger refs (`total_amount`,`overdue_amount`,`voucher_count`); dims (`party_name`,`bill_ref`,`ledger_group`,`month`).
Follow-ups: If prior_query is present and current message modifies time/filter/limit/metric/dimension of prior_query (e.g. "Aur pichhle mahine?", "Ab sirf TimeNet ka"), return action='patch' with patch only.
Time ranges: Always set time_period (or set_time_period) with exact verbatim quote from message; never invent ISO dates for relative words ("pichhle mahine", "is saal"). If no date range asked, leave time_period=null, from_date=null, to_date=null.
Filters: For comparing 2+ suppliers/items ("A aur B compare karo"), use op='in' with values=['A','B']. Always quote filter names accurately from message. Set order_by cleanly to a metric or dimension in the query."""


class AnalyticsPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["query", "patch", "clarify"]
    query: SemanticQuery | None = None
    patch: QueryPatch | None = None
    clarification: str | None = Field(default=None, max_length=250)

    @model_validator(mode="after")
    def _validate_plan(self):
        if self.action == "query" and self.query is None:
            raise ValueError("action='query' requires 'query'")
        if self.action == "patch" and self.patch is None:
            raise ValueError("action='patch' requires 'patch'")
        if self.action == "clarify" and not (self.clarification and self.clarification.strip()):
            raise ValueError("action='clarify' requires 'clarification'")
        return self


def analytics_schema() -> dict[str, Any]:
    def _compact(node: Any) -> Any:
        if isinstance(node, list):
            return [_compact(v) for v in node]
        if isinstance(node, dict):
            return {k: _compact(v) for k, v in node.items() if k not in ("title", "default")}
        return node

    schema = _compact(AnalyticsPlan.model_json_schema())
    if isinstance(schema.get("properties"), dict):
        schema["required"] = list(schema["properties"])
    for definition in schema.get("$defs", {}).values():
        if definition.get("type") == "object" and isinstance(definition.get("properties"), dict):
            definition["required"] = list(definition["properties"])
    return schema


def _sanitize_filter_grounding(query: SemanticQuery, message: str, prior_query: SemanticQuery | None) -> SemanticQuery:
    """Prevent ungrounded hallucinated party/item filter terms not in message or prior_query."""
    prior_terms: set[str] = set()
    if prior_query:
        for f in prior_query.filters:
            if f.field in ("party_name", "item_name"):
                if f.value:
                    prior_terms.add(f.value.casefold())
                for v in f.values or []:
                    prior_terms.add(v.casefold())
    cleaned = []
    for f in query.filters:
        if f.field in ("party_name", "item_name"):
            vals = f.values if f.op == "in" else ([f.value] if f.value else [])
            if not all(_term_in_message(v, message) or v.casefold() in prior_terms for v in vals):
                raise ValueError(f"Filter {f.field} lacks message/context evidence")
        cleaned.append(f)
    return query.model_copy(update={"filters": cleaned})


async def _plan_gemini(user_json: str, *, timeout_seconds: float = 10) -> str:
    from app.ai.engine_manager import call_gemini_json

    content, _ = await call_gemini_json(
        ANALYTICS_SYSTEM,
        user_json,
        schema=analytics_schema(),
        timeout_seconds=timeout_seconds,
        max_output_tokens=768,
    )
    return content


async def _plan_groq(user_json: str) -> str:
    settings = get_settings()
    provider = GroqProvider(settings)
    key = settings.ai_api_key or settings.groq_api_key
    if not key or not groq_gateway.enabled() or urlparse(provider.base_url).hostname != "api.groq.com":
        raise RuntimeError("Groq analytics planner unavailable")
    body = {
        "model": "openai/gpt-oss-20b",
        "temperature": 0,
        "reasoning_effort": "low",
        "max_completion_tokens": 900,
        "messages": [
            {"role": "system", "content": ANALYTICS_SYSTEM},
            {"role": "user", "content": user_json},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "analytics_plan", "strict": True, "schema": analytics_schema()},
        },
    }
    data = await asyncio.wait_for(
        asyncio.to_thread(_post_json, provider.base_url, body, {"Authorization": "Bearer " + key}, timeout_seconds=8, max_attempts=1),
        timeout=9,
    )
    return data["choices"][0]["message"]["content"]


async def plan_analytics_query(
    message: str,
    context: dict[str, Any],
) -> tuple[SemanticQuery | None, str | None]:
    """Plan and validate a SemanticQuery or QueryPatch against server time and message evidence."""
    last_read = context.get("last_read") or {}
    raw_prior = last_read.get("semantic_query")
    prior_query = SemanticQuery.model_validate(raw_prior) if isinstance(raw_prior, dict) else None
    today_date = context.get("today_date")

    user_json = json.dumps(
        {
            "current_message": message,
            "prior_query": raw_prior,
        },
        ensure_ascii=False,
    )

    from app.ai.engine_manager import EngineRequestError, EngineTimeout, get_active_engine

    engine = await get_active_engine()
    failover_enabled = os.getenv("PHILIXA_CROSS_PROVIDER_FAILOVER", "1") == "1"

    if engine == "gemini":
        try:
            raw_content = await _plan_gemini(user_json, timeout_seconds=10)
        except (EngineRequestError, EngineTimeout) as exc:
            eligible = isinstance(exc, EngineTimeout) or exc.status in (404, 429, 500, 502, 503, 504)
            if failover_enabled and eligible:
                raw_content = await _plan_groq(user_json)
            else:
                raise
    else:
        raw_content = await _plan_groq(user_json)

    plan = AnalyticsPlan.model_validate_json(raw_content)
    if plan.action == "clarify":
        return None, plan.clarification

    if plan.action == "patch":
        if prior_query is None or plan.patch is None:
            return None, "Pichhli query ka context abhi available nahi hai; kripya poora sawal poochhein."
        patched = apply_query_patch(prior_query, plan.patch, today_date=today_date, message=message)
        return _sanitize_filter_grounding(patched, message, prior_query), None

    assert plan.query is not None
    dated = resolve_query_dates(plan.query, today_date=today_date, message=message)
    return _sanitize_filter_grounding(dated, message, prior_query), None


_METRIC_LABELS: dict[str, str] = {
    "total_spend": "Total Spend",
    "total_sales": "Total Sales",
    "total_amount": "Total Amount",
    "total_qty": "Qty",
    "avg_rate": "Avg Rate",
    "total_discount": "Discount",
    "voucher_count": "Vouchers",
    "net_tax_amount": "Est. GST",
    "closing_balance": "Closing Balance",
    "closing_qty": "Closing Qty",
    "closing_value": "Closing Value",
    "overdue_amount": "Overdue",
}

_DIM_LABELS: dict[str, str] = {
    "item_name": "Item",
    "party_name": "Party",
    "voucher_type": "Voucher Type",
    "voucher_date": "Date",
    "month": "Month",
    "gst_rate": "GST Rate",
    "ledger_group": "Group",
    "parent_group": "Group",
    "hsn_code": "HSN",
    "bill_ref": "Bill Ref",
    "unit": "Unit",
}

_DATASET_TITLES: dict[str, str] = {
    "purchase_items": "Purchase Analytics",
    "sales_items": "Sales Analytics",
    "vouchers": "Voucher Summary",
    "ledger_balances": "Ledger Balances",
    "stock_balances": "Stock Valuation & Balances",
    "bills_outstanding": "Bills & Receivables/Payables",
}


def _fmt_qty_compact(raw: str) -> str:
    d = Decimal(raw)
    if d == d.to_integral():
        return str(int(d))
    return format(d.normalize(), "f")


def _format_cell(key: str, val: Any, is_metric: bool) -> str:
    if val is None or str(val).strip() == "":
        return "N/A"
    if key == "gst_rate":
        return f"{_fmt_qty_compact(str(val))}%"
    if not is_metric:
        return str(val)
    if key in CURRENCY_METRICS:
        return f"₹{_fmt_inr(Decimal(str(val)))}"
    if key in QTY_METRICS:
        return _fmt_qty_compact(str(val))
    return str(val)


def _format_analytics_response(
    company_name: str,
    query: SemanticQuery,
    exec_result: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    rows = exec_result["rows"]
    dims = exec_result["dimensions"]
    metrics = exec_result["metrics"]
    totals = exec_result["totals"]
    wm = exec_result["watermark"]
    mixed_unit = bool(exec_result.get("mixed_unit_split"))
    primary_m = query.order_by if (query.order_by in metrics) else metrics[0]
    period_str = f"{query.from_date} to {query.to_date}" if query.from_date and query.to_date else None

    if not rows:
        period_note = f" ({period_str})" if period_str else ""
        headline = f"**{company_name}** mein is query/period{period_note} ke liye koi matching Tally record nahi mila."
    elif not dims:
        parts = [f"**{_METRIC_LABELS.get(m, m)}**: **{_format_cell(m, rows[0][m], True)}**" for m in metrics]
        headline = f"**{company_name}** — " + " · ".join(parts)
    else:
        top = rows[0]
        if query.order_by == "voucher_date" and "voucher_date" in dims:
            when = top.get("voucher_date") or "N/A"
            non_date = [_format_cell(d, top.get(d), False) for d in dims if d not in ("voucher_date", "unit")]
            subject = " · ".join(p for p in non_date if p and p != "N/A") or "Entry"
            top_val = _format_cell(primary_m, top.get(primary_m), True)
            if primary_m in QTY_METRICS and top.get("unit"):
                top_val = f"{top_val} {top['unit']}"
            tag_lbl = "Earliest" if query.order_dir == "asc" else "Latest"
            headline = f"**{company_name}** — {tag_lbl} (**{when}**): **{subject}** (**{top_val}**)."
        else:
            label_dim = dims[0]
            top_label = _format_cell(label_dim, top.get(label_dim), False)
            top_val = _format_cell(primary_m, top.get(primary_m), True)
            if primary_m in QTY_METRICS and top.get("unit"):
                top_val = f"{top_val} {top['unit']}"
            extra = ""
            if len(rows) > 1 and primary_m in totals and primary_m not in QTY_METRICS:
                extra = f" · Total ({len(rows)} rows): **{_format_cell(primary_m, totals[primary_m], True)}**"
            elif mixed_unit and primary_m in QTY_METRICS:
                extra = " · Alag-alag units ko alag rakha gaya hai (unit-wise breakdown neeche hai)"
            period_tag = f" ({period_str})" if period_str else ""
            headline = f"**{company_name}**{period_tag} — Top **{top_label}**: **{top_val}**{extra}."

    headers = [_DIM_LABELS.get(d, d) for d in dims] + [_METRIC_LABELS.get(m, m) for m in metrics]
    table_rows: list[list[str]] = []
    for row in rows:
        trow = [_format_cell(d, row.get(d), False) for d in dims] + [
            _format_cell(m, row.get(m), True) for m in metrics
        ]
        table_rows.append(trow)

    note_parts: list[str] = []
    if mixed_unit:
        note_parts.append("Alag units (e.g. bags vs Nos) ko kabhi mix/add nahi kiya gaya.")
    if any(r.get("gst_rate") is None for r in rows) and "gst_rate" in dims:
        note_parts.append("'N/A' un items ke liye hai jinki Tally master mein item-level GST rate set nahi thi.")

    title = _DATASET_TITLES.get(query.dataset, "Tally Analytics")
    report_payload = {
        "company": company_name,
        "title": title,
        "dataset": query.dataset,
        "columns": headers,
        "rows": table_rows,
        "total_rows": len(table_rows),
        "synced_at": wm.get("last_synced_at"),
        "alter_id": wm.get("last_voucher_alter_id"),
        "period": period_str,
        "note": " ".join(note_parts) if note_parts else None,
    }
    return headline, report_payload


_DEFAULT_DATASET_METRICS: dict[str, list[str]] = {
    "purchase_items": ["total_spend"],
    "sales_items": ["total_sales"],
    "vouchers": ["total_amount", "voucher_count"],
    "ledger_balances": ["closing_balance"],
    "stock_balances": ["closing_value", "closing_qty"],
    "bills_outstanding": ["total_amount", "overdue_amount"],
}


def _spec_filters(spec: AnalyticsSpec) -> list[SemanticFilter]:
    out: list[SemanticFilter] = []
    if len(spec.parties) == 1:
        out.append(SemanticFilter(field="party_name", op="eq", value=spec.parties[0]))
    elif len(spec.parties) > 1:
        out.append(SemanticFilter(field="party_name", op="in", values=list(spec.parties)))
    if len(spec.items) == 1:
        out.append(SemanticFilter(field="item_name", op="eq", value=spec.items[0]))
    elif len(spec.items) > 1:
        out.append(SemanticFilter(field="item_name", op="in", values=list(spec.items)))
    if spec.party_role == "supplier":
        out.append(SemanticFilter(field="is_supplier", op="eq", value="true"))
    elif spec.party_role == "customer":
        out.append(SemanticFilter(field="is_customer", op="eq", value="true"))
    return out


def compile_analytics_spec(
    spec: AnalyticsSpec,
    *,
    report_dates: list[dict[str, Any]] | None = None,
    prior_query: SemanticQuery | None = None,
) -> SemanticQuery:
    """Deterministically compile single-call AnalyticsSpec (+ server-resolved report_dates) into SemanticQuery."""
    dates = {d["field"]: d["value"] for d in (report_dates or []) if isinstance(d, dict) and d.get("field") and d.get("value")}
    from_date = dates.get("from_date")
    to_date = dates.get("to_date") or dates.get("as_of")
    new_filters = _spec_filters(spec)

    if spec.op == "patch" and prior_query is not None:
        dataset = spec.dataset or prior_query.dataset
        ds_spec = DATASET_SPECS[dataset]
        filtered = [f for f in new_filters if f.field in ds_spec["filters"]]
        set_metrics = [m for m in spec.metrics if m in ds_spec["metrics"]] or None
        set_dims = [d for d in spec.dimensions if d in ds_spec["dimensions"]] if spec.dimensions else None
        remove_fields = (
            [f.field for f in prior_query.filters]
            if spec.clear_filters
            else None
        )
        patch = QueryPatch(
            set_dataset=spec.dataset,
            set_metrics=set_metrics,
            set_dimensions=set_dims,
            add_or_replace_filters=filtered or None,
            remove_filter_fields=remove_fields,
            clear_time_period=spec.clear_period,
            set_order_by=spec.order_by,
            set_order_dir=spec.order_dir,
            set_limit=spec.limit,
        )
        patched = apply_query_patch(prior_query, patch)
        if not spec.clear_period and (from_date or to_date) and ds_spec["date_col"] is not None:
            patched = patched.model_copy(update={"from_date": from_date, "to_date": to_date})
        return patched

    dataset = spec.dataset or "purchase_items"
    ds_spec = DATASET_SPECS[dataset]
    metrics = [m for m in spec.metrics if m in ds_spec["metrics"]]
    if not metrics:
        metrics = list(_DEFAULT_DATASET_METRICS[dataset])
    dimensions = [d for d in spec.dimensions if d in ds_spec["dimensions"]]
    filters = [f for f in new_filters if f.field in ds_spec["filters"]]
    order_by = spec.order_by if (spec.order_by in set(metrics) | set(dimensions)) else metrics[0]
    order_dir = spec.order_dir or "desc"
    limit = spec.limit or 25
    return SemanticQuery(
        dataset=dataset,
        metrics=metrics,
        dimensions=dimensions,
        filters=filters,
        order_by=order_by,
        order_dir=order_dir,
        limit=limit,
        from_date=from_date if ds_spec["date_col"] is not None else None,
        to_date=to_date if ds_spec["date_col"] is not None else None,
    )


async def run_analytics_query(
    db: AsyncSession,
    principal: Any,
    company_id: str,
    message: str,
    *,
    context: dict[str, Any],
    analytics_spec: AnalyticsSpec | None = None,
    report_dates: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Authorize company, compile SemanticQuery, query RLS warehouse (or fallback cleanly)."""
    company = await drafts.company_for(db, principal, company_id)
    today_date = context.get("today_date")
    last_read = context.get("last_read") or {}
    raw_prior = last_read.get("semantic_query")
    prior_query = SemanticQuery.model_validate(raw_prior) if isinstance(raw_prior, dict) else None

    try:
        if analytics_spec is not None:
            planned_query = compile_analytics_spec(
                analytics_spec,
                report_dates=report_dates,
                prior_query=prior_query,
            )
            clarification_msg = None
        else:
            planned_query, clarification_msg = await plan_analytics_query(message, context)
    except (ValidationError, ValueError):
        return {
            "response": "Is query ka structure clear nahi ban paya. Kripya metric aur filter thoda clear likhkar dubara poochhein.",
            "status": "needs_input",
            "response_kind": "routing_clarification",
            "can_resume": False,
        }

    if clarification_msg is not None or planned_query is None:
        return {
            "response": clarification_msg or "Aap kis data ya period ki report chahte hain? Thoda clear batayein.",
            "status": "needs_input",
            "response_kind": "routing_clarification",
            "can_resume": False,
        }

    exec_result = await execute_semantic_query(
        principal.organization_id,
        company.id,
        planned_query,
        today_date=today_date,
    )

    if not exec_result.get("warehouse_ready"):
        warehouse_only_dims = {"gst_rate", "hsn_code", "month", "parent_group", "ledger_group", "bill_ref"}
        if planned_query.dataset == "purchase_items" and not any(
            d in warehouse_only_dims for d in planned_query.dimensions
        ):
            from app.services.tally.supplier_purchase_read import read as history_read

            party = next((f.value for f in planned_query.filters if f.field == "party_name" and f.op == "eq"), None)
            item = next((f.value for f in planned_query.filters if f.field == "item_name" and f.op == "eq"), None)
            ranking = (
                "top_qty"
                if "total_qty" in planned_query.metrics and planned_query.order_by == "total_qty"
                else ("top_supplier" if "party_name" in planned_query.dimensions else "top_spend")
            )
            fallback = await history_read(
                db,
                principal,
                company.id,
                party,
                item_name=item,
                from_date=planned_query.from_date,
                to_date=planned_query.to_date,
                ranking=ranking,
            )
            return {
                **fallback,
                "status": fallback.get("status")
                or ("needs_input" if fallback.get("needs_clarification") or fallback.get("unavailable") else "completed"),
                "response_kind": fallback.get("response_kind") or "domain_read",
                "can_resume": False,
            }
        return {
            "response": f"**{company.name}** ka Tally analytics warehouse sync abhi complete nahi hua hai. Thodi der baad dubara poochhein.",
            "status": "needs_input",
            "response_kind": "domain_read",
            "can_resume": False,
        }

    if exec_result.get("needs_clarification"):
        field_label = "supplier/party" if exec_result.get("field") == "party_name" else "item"
        candidates = exec_result.get("candidates") or []
        return {
            "response": f"**{exec_result.get('query')}** se milte hue ek se zyada {field_label} mile. Kripya sahi option chunein:",
            "tally_choices": [{"name": c, "command": {"text": f"{message} ({c})"}} for c in candidates],
            "needs_clarification": True,
            "status": "needs_input",
            "response_kind": "domain_read",
            "can_resume": False,
        }

    resolved_query = SemanticQuery.model_validate(exec_result["query"])
    headline, report_payload = _format_analytics_response(company.name, resolved_query, exec_result)

    return {
        "response": headline,
        "analytics_report": report_payload,
        "semantic_query": exec_result["query"],
        "period": {
            "from_date": resolved_query.from_date,
            "to_date": resolved_query.to_date,
        },
        "data_source": "warehouse_rls",
        "status": "completed",
        "response_kind": "domain_read",
        "can_resume": False,
    }
