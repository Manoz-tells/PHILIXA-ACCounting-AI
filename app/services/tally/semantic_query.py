"""Universal typed SemanticQuery DSL, pg_trgm entity resolution, and parameterized PostgreSQL compiler."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
import difflib
import logging
import re
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tally_warehouse import DimTallyLedger, TallySyncWatermark
from app.services.routing.intent_router import TimePeriod, resolve_time_period
from app.services.tally.tally_warehouse_sync import analytics_session

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

MASTER_DATASETS: frozenset[str] = frozenset({"ledger_balances", "stock_balances", "company_profile"})

_NOISE_BUSINESS_TOKENS: frozenset[str] = frozenset(
    {"m", "s", "ms", "pvt", "private", "ltd", "limited", "llp", "huf", "co", "company", "and"}
)
_BIZ_SEP_RE = re.compile(r"[^a-z0-9]+")


def _normalize_business_name(raw: str) -> str:
    """Normalize Indian firm spelling by stripping punctuation and legal noise tokens."""
    low = raw.casefold().strip()
    low = re.sub(r"\bm\s*/\s*s\b", " ", low)
    tokens = [tok for tok in _BIZ_SEP_RE.split(low) if tok]
    filtered = [tok for tok in tokens if tok not in _NOISE_BUSINESS_TOKENS]
    return " ".join(filtered or tokens).strip()

DatasetName = Literal[
    "purchase_items",
    "sales_items",
    "vouchers",
    "ledger_balances",
    "stock_balances",
    "bills_outstanding",
    "company_profile",
]

MetricName = Literal[
    "total_spend",
    "total_sales",
    "total_amount",
    "total_qty",
    "avg_rate",
    "total_discount",
    "voucher_count",
    "net_tax_amount",
    "closing_balance",
    "closing_qty",
    "closing_value",
    "overdue_amount",
]

DimensionName = Literal[
    "item_name",
    "party_name",
    "voucher_type",
    "voucher_date",
    "month",
    "gst_rate",
    "ledger_group",
    "parent_group",
    "hsn_code",
    "bill_ref",
    "unit",
    "gstin",
    "state",
    "gst_registration_type",
    "is_gst_on",
    "books_from",
]

FilterFieldName = Literal[
    "party_name",
    "item_name",
    "voucher_type",
    "gst_rate",
    "ledger_group",
    "parent_group",
    "hsn_code",
    "is_supplier",
    "is_customer",
    "unit",
    "bill_type",
    "gstin",
    "state",
]

CURRENCY_METRICS: frozenset[str] = frozenset(
    {
        "total_spend",
        "total_sales",
        "total_amount",
        "avg_rate",
        "total_discount",
        "net_tax_amount",
        "closing_balance",
        "closing_value",
        "overdue_amount",
    }
)
QTY_METRICS: frozenset[str] = frozenset({"total_qty", "closing_qty"})
UNIT_BOUNDED_METRICS: frozenset[str] = frozenset({"total_qty", "avg_rate", "closing_qty"})
NUMERIC_FILTER_FIELDS: frozenset[str] = frozenset({"gst_rate"})
BOOL_FILTER_FIELDS: frozenset[str] = frozenset({"is_supplier", "is_customer"})


class SemanticFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field: FilterFieldName
    op: Literal["eq", "in", "gte", "lte"]
    value: str | None = Field(default=None, max_length=250)
    values: list[str] | None = Field(default=None, max_length=20)

    @model_validator(mode="after")
    def _validate_operands(self):
        if self.op == "in":
            if not self.values or self.value is not None:
                raise ValueError("Filter op 'in' requires non-empty 'values' and value=None")
            if any(not isinstance(v, str) or not v.strip() for v in self.values):
                raise ValueError("Filter 'values' must be non-empty strings")
        else:
            if not self.value or not self.value.strip() or self.values is not None:
                raise ValueError("Scalar filter op requires non-empty 'value' and values=None")
        if self.field in NUMERIC_FILTER_FIELDS:
            items = self.values if self.op == "in" else [self.value]
            for raw in items or []:
                Decimal(raw.strip())
        elif self.field in BOOL_FILTER_FIELDS:
            if self.op != "eq":
                raise ValueError("Boolean filter only supports 'eq'")
            if self.value.strip().casefold() not in ("true", "false", "1", "0", "yes", "no"):
                raise ValueError("Invalid boolean filter value")
        return self


DATASET_SPECS: dict[str, dict[str, Any]] = {
    "purchase_items": {
        "from_sql": (
            "fact_tally_voucher_inventory i "
            "JOIN fact_tally_vouchers v ON v.id = i.voucher_id "
            "LEFT JOIN dim_tally_stock_items s ON s.company_id = i.company_id AND s.guid = i.item_guid "
            "LEFT JOIN dim_tally_ledgers pl ON pl.company_id = v.company_id AND pl.guid = v.party_ledger_guid"
        ),
        "base_where": (
            "v.is_cancelled = FALSE AND v.is_optional = FALSE AND v.is_deleted = FALSE "
            "AND i.voucher_type = 'Purchase'"
        ),
        "date_col": "v.voucher_date",
        "supports_unit_split": True,
        "metrics": {
            "total_spend": "COALESCE(SUM(i.amount), 0)",
            "total_amount": "COALESCE(SUM(i.amount), 0)",
            "total_qty": "COALESCE(SUM(i.quantity), 0)",
            "avg_rate": "CASE WHEN COALESCE(SUM(i.quantity), 0) > 0 THEN ROUND(SUM(i.amount) / SUM(i.quantity), 2) ELSE 0 END",
            "total_discount": "COALESCE(SUM(i.discount_amount), 0)",
            "voucher_count": "COUNT(DISTINCT i.voucher_id)",
            "net_tax_amount": "ROUND(COALESCE(SUM(i.amount * COALESCE(i.gst_rate, s.gst_rate, 0) / 100.0), 0), 2)",
        },
        "dimensions": {
            "item_name": "i.item_name",
            "party_name": "COALESCE(i.party_name, v.party_name, 'Unknown')",
            "voucher_type": "i.voucher_type",
            "voucher_date": "TO_CHAR(v.voucher_date, 'YYYY-MM-DD')",
            "month": "TO_CHAR(v.voucher_date, 'YYYY-MM')",
            "gst_rate": "COALESCE(i.gst_rate, s.gst_rate)",
            "hsn_code": "s.hsn_code",
            "parent_group": "s.parent_group",
            "unit": "COALESCE(i.unit, s.base_unit)",
        },
        "filters": {
            "party_name": "LOWER(COALESCE(i.party_name, v.party_name, ''))",
            "item_name": "LOWER(i.item_name)",
            "voucher_type": "LOWER(i.voucher_type)",
            "gst_rate": "COALESCE(i.gst_rate, s.gst_rate)",
            "parent_group": "LOWER(COALESCE(s.parent_group, ''))",
            "hsn_code": "LOWER(COALESCE(s.hsn_code, ''))",
            "unit": "LOWER(COALESCE(i.unit, s.base_unit, ''))",
            "is_supplier": "COALESCE(pl.is_supplier, FALSE)",
            "is_customer": "COALESCE(pl.is_customer, FALSE)",
        },
    },
    "sales_items": {
        "from_sql": (
            "fact_tally_voucher_inventory i "
            "JOIN fact_tally_vouchers v ON v.id = i.voucher_id "
            "LEFT JOIN dim_tally_stock_items s ON s.company_id = i.company_id AND s.guid = i.item_guid "
            "LEFT JOIN dim_tally_ledgers pl ON pl.company_id = v.company_id AND pl.guid = v.party_ledger_guid"
        ),
        "base_where": (
            "v.is_cancelled = FALSE AND v.is_optional = FALSE AND v.is_deleted = FALSE "
            "AND i.voucher_type = 'Sales'"
        ),
        "date_col": "v.voucher_date",
        "supports_unit_split": True,
        "metrics": {
            "total_sales": "COALESCE(SUM(i.amount), 0)",
            "total_amount": "COALESCE(SUM(i.amount), 0)",
            "total_qty": "COALESCE(SUM(i.quantity), 0)",
            "avg_rate": "CASE WHEN COALESCE(SUM(i.quantity), 0) > 0 THEN ROUND(SUM(i.amount) / SUM(i.quantity), 2) ELSE 0 END",
            "total_discount": "COALESCE(SUM(i.discount_amount), 0)",
            "voucher_count": "COUNT(DISTINCT i.voucher_id)",
            "net_tax_amount": "ROUND(COALESCE(SUM(i.amount * COALESCE(i.gst_rate, s.gst_rate, 0) / 100.0), 0), 2)",
        },
        "dimensions": {
            "item_name": "i.item_name",
            "party_name": "COALESCE(i.party_name, v.party_name, 'Unknown')",
            "voucher_type": "i.voucher_type",
            "voucher_date": "TO_CHAR(v.voucher_date, 'YYYY-MM-DD')",
            "month": "TO_CHAR(v.voucher_date, 'YYYY-MM')",
            "gst_rate": "COALESCE(i.gst_rate, s.gst_rate)",
            "hsn_code": "s.hsn_code",
            "parent_group": "s.parent_group",
            "unit": "COALESCE(i.unit, s.base_unit)",
        },
        "filters": {
            "party_name": "LOWER(COALESCE(i.party_name, v.party_name, ''))",
            "item_name": "LOWER(i.item_name)",
            "voucher_type": "LOWER(i.voucher_type)",
            "gst_rate": "COALESCE(i.gst_rate, s.gst_rate)",
            "parent_group": "LOWER(COALESCE(s.parent_group, ''))",
            "hsn_code": "LOWER(COALESCE(s.hsn_code, ''))",
            "unit": "LOWER(COALESCE(i.unit, s.base_unit, ''))",
            "is_supplier": "COALESCE(pl.is_supplier, FALSE)",
            "is_customer": "COALESCE(pl.is_customer, FALSE)",
        },
    },
    "vouchers": {
        "from_sql": (
            "fact_tally_vouchers v "
            "LEFT JOIN dim_tally_ledgers pl ON pl.company_id = v.company_id AND pl.guid = v.party_ledger_guid"
        ),
        "base_where": "v.is_cancelled = FALSE AND v.is_optional = FALSE AND v.is_deleted = FALSE",
        "date_col": "v.voucher_date",
        "supports_unit_split": False,
        "metrics": {
            "total_amount": "COALESCE(SUM(v.total_amount), 0)",
            "total_spend": "COALESCE(SUM(CASE WHEN v.voucher_type = 'Purchase' THEN v.total_amount ELSE 0 END), 0)",
            "total_sales": "COALESCE(SUM(CASE WHEN v.voucher_type = 'Sales' THEN v.total_amount ELSE 0 END), 0)",
            "voucher_count": "COUNT(*)",
        },
        "dimensions": {
            "party_name": "COALESCE(v.party_name, 'Unassigned')",
            "voucher_type": "v.voucher_type",
            "voucher_date": "TO_CHAR(v.voucher_date, 'YYYY-MM-DD')",
            "month": "TO_CHAR(v.voucher_date, 'YYYY-MM')",
        },
        "filters": {
            "party_name": "LOWER(COALESCE(v.party_name, ''))",
            "voucher_type": "LOWER(v.voucher_type)",
            "is_supplier": "COALESCE(pl.is_supplier, FALSE)",
            "is_customer": "COALESCE(pl.is_customer, FALSE)",
        },
    },
    "ledger_balances": {
        "from_sql": "dim_tally_ledgers l",
        "base_where": "l.is_deleted = FALSE",
        "date_col": None,
        "supports_unit_split": False,
        "metrics": {
            "closing_balance": "COALESCE(SUM(l.closing_balance), 0)",
            "voucher_count": "COUNT(*)",
        },
        "dimensions": {
            "party_name": "l.name",
            "parent_group": "COALESCE(l.parent_group, 'Primary')",
            "ledger_group": "COALESCE(l.parent_group, 'Primary')",
            "gstin": "l.gstin",
            "state": "l.state",
            "gst_registration_type": "l.gst_registration_type",
        },
        "filters": {
            "party_name": "LOWER(l.name)",
            "parent_group": "LOWER(COALESCE(l.parent_group, ''))",
            "ledger_group": "LOWER(COALESCE(l.parent_group, ''))",
            "gstin": "LOWER(COALESCE(l.gstin, ''))",
            "state": "LOWER(COALESCE(l.state, ''))",
            "is_supplier": "l.is_supplier",
            "is_customer": "l.is_customer",
        },
    },
    "company_profile": {
        "from_sql": "tally_sync_watermarks w",
        "base_where": "TRUE",
        "date_col": None,
        "supports_unit_split": False,
        "metrics": {
            "voucher_count": "COUNT(*)",
        },
        "dimensions": {
            "is_gst_on": "CASE WHEN w.is_gst_on IS TRUE THEN 'Yes' WHEN w.is_gst_on IS FALSE THEN 'No' ELSE 'Unknown' END",
            "gstin": "w.company_gstin",
            "state": "w.company_state",
            "books_from": "TO_CHAR(w.books_from, 'YYYY-MM-DD')",
        },
        "filters": {},
    },
    "stock_balances": {
        "from_sql": "dim_tally_stock_items s",
        "base_where": "s.is_deleted = FALSE",
        "date_col": None,
        "supports_unit_split": True,
        "metrics": {
            "closing_qty": "COALESCE(SUM(s.closing_qty), 0)",
            "closing_value": "COALESCE(SUM(s.closing_value), 0)",
            "voucher_count": "COUNT(*)",
        },
        "dimensions": {
            "item_name": "s.name",
            "parent_group": "COALESCE(s.parent_group, 'Primary')",
            "hsn_code": "s.hsn_code",
            "gst_rate": "s.gst_rate",
            "unit": "s.base_unit",
        },
        "filters": {
            "item_name": "LOWER(s.name)",
            "parent_group": "LOWER(COALESCE(s.parent_group, ''))",
            "hsn_code": "LOWER(COALESCE(s.hsn_code, ''))",
            "gst_rate": "s.gst_rate",
            "unit": "LOWER(COALESCE(s.base_unit, ''))",
        },
    },
    "bills_outstanding": {
        "from_sql": "fact_tally_voucher_ledgers vl JOIN fact_tally_vouchers v ON v.id = vl.voucher_id",
        "base_where": (
            "v.is_cancelled = FALSE AND v.is_optional = FALSE AND v.is_deleted = FALSE "
            "AND vl.bill_ref_name IS NOT NULL"
        ),
        "date_col": "v.voucher_date",
        "supports_unit_split": False,
        "metrics": {
            "total_amount": "ABS(COALESCE(SUM(vl.amount), 0))",
            "overdue_amount": (
                "ABS(COALESCE(SUM(CASE WHEN vl.due_date IS NOT NULL AND vl.due_date < :today_date "
                "THEN vl.amount ELSE 0 END), 0))"
            ),
            "voucher_count": "COUNT(DISTINCT vl.voucher_id)",
        },
        "dimensions": {
            "party_name": "vl.ledger_name",
            "bill_ref": "vl.bill_ref_name",
            "ledger_group": "COALESCE(vl.ledger_group, 'Unassigned')",
            "voucher_date": "TO_CHAR(v.voucher_date, 'YYYY-MM-DD')",
            "month": "TO_CHAR(v.voucher_date, 'YYYY-MM')",
        },
        "filters": {
            "party_name": "LOWER(vl.ledger_name)",
            "ledger_group": "LOWER(COALESCE(vl.ledger_group, ''))",
            "bill_type": "LOWER(COALESCE(vl.bill_type, ''))",
        },
    },
}


class SemanticQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dataset: DatasetName
    metrics: list[MetricName] = Field(min_length=1, max_length=6)
    dimensions: list[DimensionName] = Field(default_factory=list, max_length=4)
    filters: list[SemanticFilter] = Field(default_factory=list, max_length=8)
    order_by: str | None = Field(default=None, max_length=40)
    order_dir: Literal["asc", "desc"] = "desc"
    limit: int = Field(default=25, ge=1, le=100)
    time_period: TimePeriod | None = None
    from_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    to_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    live_verify: bool = False

    @model_validator(mode="after")
    def _validate_semantics(self):
        self.metrics = list(dict.fromkeys(self.metrics))
        self.dimensions = list(dict.fromkeys(self.dimensions))
        spec = DATASET_SPECS[self.dataset]
        bad_metrics = [m for m in self.metrics if m not in spec["metrics"]]
        if bad_metrics:
            raise ValueError(f"Unsupported metric(s) {bad_metrics} for dataset {self.dataset}")
        bad_dims = [d for d in self.dimensions if d not in spec["dimensions"]]
        if bad_dims:
            raise ValueError(f"Unsupported dimension(s) {bad_dims} for dataset {self.dataset}")
        bad_filters = [f.field for f in self.filters if f.field not in spec["filters"]]
        if bad_filters:
            raise ValueError(f"Unsupported filter(s) {bad_filters} for dataset {self.dataset}")
        if self.order_by is not None and self.order_by not in set(self.metrics) | set(self.dimensions):
            raise ValueError(f"order_by '{self.order_by}' must appear in metrics or dimensions")
        if self.from_date and self.to_date and self.from_date > self.to_date:
            raise ValueError("Invalid report range")
        return self


class QueryPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    set_dataset: DatasetName | None = None
    set_metrics: list[MetricName] | None = Field(default=None, min_length=1, max_length=6)
    set_dimensions: list[DimensionName] | None = Field(default=None, max_length=4)
    add_or_replace_filters: list[SemanticFilter] | None = Field(default=None, max_length=8)
    remove_filter_fields: list[FilterFieldName] | None = Field(default=None, max_length=8)
    set_time_period: TimePeriod | None = None
    clear_time_period: bool = False
    set_order_by: str | None = Field(default=None, max_length=40)
    set_order_dir: Literal["asc", "desc"] | None = None
    set_limit: int | None = Field(default=None, ge=1, le=100)


def resolve_query_dates(
    query: SemanticQuery,
    *,
    today_date: str | None = None,
    message: str = "",
) -> SemanticQuery:
    """Resolve TimePeriod on a SemanticQuery into server-owned ISO from_date/to_date."""
    if query.time_period is None:
        return query
    resolved = resolve_time_period(query.time_period, today=today_date, message=message)
    dates = {d.field: d.value for d in resolved}
    return query.model_copy(
        update={
            "time_period": None,
            "from_date": dates.get("from_date"),
            "to_date": dates.get("to_date") or dates.get("as_of"),
        }
    )


def apply_query_patch(
    prior: SemanticQuery,
    patch: QueryPatch,
    *,
    today_date: str | None = None,
    message: str = "",
) -> SemanticQuery:
    """Apply a structured QueryPatch deterministically to a prior SemanticQuery AST."""
    dataset = patch.set_dataset or prior.dataset
    spec = DATASET_SPECS[dataset]

    metrics = list(patch.set_metrics) if patch.set_metrics is not None else [m for m in prior.metrics if m in spec["metrics"]]
    if not metrics:
        metrics = [next(iter(spec["metrics"]))]

    dimensions = (
        list(patch.set_dimensions)
        if patch.set_dimensions is not None
        else [d for d in prior.dimensions if d in spec["dimensions"]]
    )

    filters_by_field: dict[str, SemanticFilter] = {
        f.field: f for f in prior.filters if f.field in spec["filters"]
    }
    if patch.remove_filter_fields:
        for field in patch.remove_filter_fields:
            filters_by_field.pop(field, None)
    if patch.add_or_replace_filters:
        for flt in patch.add_or_replace_filters:
            filters_by_field[flt.field] = flt
    filters = list(filters_by_field.values())

    from_date = prior.from_date
    to_date = prior.to_date
    time_period = None
    if patch.clear_time_period or spec["date_col"] is None:
        from_date = None
        to_date = None
    elif patch.set_time_period is not None:
        resolved = resolve_time_period(patch.set_time_period, today=today_date, message=message)
        dates = {d.field: d.value for d in resolved}
        from_date = dates.get("from_date")
        to_date = dates.get("to_date") or dates.get("as_of")

    order_by = patch.set_order_by if patch.set_order_by is not None else prior.order_by
    if order_by not in set(metrics) | set(dimensions):
        order_by = metrics[0]
    order_dir = patch.set_order_dir or prior.order_dir
    limit = patch.set_limit if patch.set_limit is not None else prior.limit

    return SemanticQuery(
        dataset=dataset,
        metrics=metrics,
        dimensions=dimensions,
        filters=filters,
        order_by=order_by,
        order_dir=order_dir,
        limit=limit,
        time_period=time_period,
        from_date=from_date,
        to_date=to_date,
        live_verify=prior.live_verify,
    )


def effective_dimensions(query: SemanticQuery) -> tuple[list[str], bool]:
    """Enforce mixed-unit safety: never aggregate quantities across unsplit units."""
    spec = DATASET_SPECS[query.dataset]
    dims = list(query.dimensions)
    forced_unit = False
    if spec["supports_unit_split"] and any(m in UNIT_BOUNDED_METRICS for m in query.metrics) and "unit" not in dims:
        dims.append("unit")
        forced_unit = True
    return dims, forced_unit


def _coerce_filter_param(field: str, raw_val: str) -> Any:
    text_val = raw_val.strip()
    if field in NUMERIC_FILTER_FIELDS:
        return Decimal(text_val)
    if field in BOOL_FILTER_FIELDS:
        return text_val.casefold() in ("true", "1", "yes")
    return text_val.lower()


def compile_semantic_query(
    query: SemanticQuery,
    *,
    today_date: str | None = None,
) -> tuple[str, dict[str, Any], list[str], bool]:
    """Compile a validated SemanticQuery into a strictly parameterized PostgreSQL SELECT."""
    spec = DATASET_SPECS[query.dataset]
    eff_dims, forced_unit = effective_dimensions(query)

    select_parts: list[str] = []
    group_parts: list[str] = []
    valid_order_aliases: dict[str, str] = {}

    for d in eff_dims:
        expr = spec["dimensions"][d]
        alias = f"dim_{d}"
        select_parts.append(f"{expr} AS {alias}")
        group_parts.append(expr)
        valid_order_aliases[d] = alias

    for m in query.metrics:
        expr = spec["metrics"][m]
        alias = f"met_{m}"
        select_parts.append(f"{expr} AS {alias}")
        valid_order_aliases[m] = alias

    where_parts: list[str] = [spec["base_where"]]
    params: dict[str, Any] = {}

    if query.dataset == "bills_outstanding":
        ref_today = date.fromisoformat(today_date) if today_date else datetime.now(IST).date()
        params["today_date"] = ref_today

    if spec["date_col"] is not None:
        if query.from_date:
            params["from_date"] = date.fromisoformat(query.from_date)
            where_parts.append(f"{spec['date_col']} >= :from_date")
        if query.to_date:
            params["to_date"] = date.fromisoformat(query.to_date)
            where_parts.append(f"{spec['date_col']} <= :to_date")

    for idx, flt in enumerate(query.filters):
        col_expr = spec["filters"][flt.field]
        pname = f"p_{idx}"
        is_lineage_group = query.dataset == "ledger_balances" and flt.field in ("ledger_group", "parent_group")
        if flt.op == "eq":
            params[pname] = _coerce_filter_param(flt.field, flt.value or "")
            if is_lineage_group:
                where_parts.append(
                    f"(LOWER(COALESCE(l.parent_group, '')) = :{pname} "
                    f"OR COALESCE(l.group_lineage, '') LIKE '%|' || :{pname} || '|%')"
                )
            else:
                where_parts.append(f"{col_expr} = :{pname}")
        elif flt.op == "gte":
            params[pname] = _coerce_filter_param(flt.field, flt.value or "")
            where_parts.append(f"{col_expr} >= :{pname}")
        elif flt.op == "lte":
            params[pname] = _coerce_filter_param(flt.field, flt.value or "")
            where_parts.append(f"{col_expr} <= :{pname}")
        elif flt.op == "in":
            ph_list: list[str] = []
            lineage_clauses: list[str] = []
            for jdx, raw_v in enumerate(flt.values or []):
                sub_p = f"{pname}_{jdx}"
                params[sub_p] = _coerce_filter_param(flt.field, raw_v)
                ph_list.append(f":{sub_p}")
                if is_lineage_group:
                    lineage_clauses.append(
                        f"(LOWER(COALESCE(l.parent_group, '')) = :{sub_p} "
                        f"OR COALESCE(l.group_lineage, '') LIKE '%|' || :{sub_p} || '|%')"
                    )
            if is_lineage_group and lineage_clauses:
                where_parts.append("(" + " OR ".join(lineage_clauses) + ")")
            else:
                where_parts.append(f"{col_expr} IN ({', '.join(ph_list)})")

    order_key = query.order_by or query.metrics[0]
    order_alias = valid_order_aliases[order_key]
    order_dir = "ASC" if query.order_dir == "asc" else "DESC"

    params["limit_n"] = int(query.limit)

    sql_lines = [
        f"SELECT {', '.join(select_parts)}",
        f"FROM {spec['from_sql']}",
        f"WHERE {' AND '.join(where_parts)}",
    ]
    if group_parts:
        sql_lines.append(f"GROUP BY {', '.join(group_parts)}")
    order_clause = f"ORDER BY {order_alias} {order_dir} NULLS LAST"
    if order_key == "voucher_date" and spec["date_col"] is not None:
        order_clause += f", MAX(v.alter_id) {order_dir}"
    sql_lines.append(order_clause)
    sql_lines.append("LIMIT :limit_n")

    return "\n".join(sql_lines), params, eff_dims, forced_unit


async def _resolve_one_entity(ro_db: AsyncSession, table_name: str, raw_term: str) -> tuple[str | None, list[str]]:
    term = raw_term.strip()
    if not term:
        return None, []
    exact_sql = text(
        f"SELECT name FROM {table_name} "
        "WHERE is_deleted = FALSE AND lower(name) = lower(:q) LIMIT 2"
    )
    exact_rows = list((await ro_db.scalars(exact_sql, {"q": term})).all())
    if len(exact_rows) == 1:
        return exact_rows[0], []

    norm_q = _normalize_business_name(term) or term.casefold()
    fuzzy_sql = text(
        f"SELECT name, "
        "GREATEST("
        "word_similarity(lower(:q), lower(name)), "
        "similarity(lower(:q), lower(name)), "
        "word_similarity(:norm_q, lower(name)), "
        "1.0 - (levenshtein(left(:norm_q, 255), left(lower(name), 255))::float / GREATEST(length(:norm_q), length(name), 1))"
        ") AS sim "
        f"FROM {table_name} "
        "WHERE is_deleted = FALSE AND ("
        "word_similarity(lower(:q), lower(name)) >= 0.40 "
        "OR similarity(lower(:q), lower(name)) >= 0.30 "
        "OR word_similarity(:norm_q, lower(name)) >= 0.45 "
        "OR lower(name) LIKE '%' || :norm_q || '%' "
        "OR levenshtein(left(:norm_q, 255), left(lower(name), 255)) <= 2"
        ") "
        "ORDER BY sim DESC, name ASC LIMIT 8"
    )
    raw_candidates = [(r[0], float(r[1])) for r in (await ro_db.execute(fuzzy_sql, {"q": term, "norm_q": norm_q})).all()]
    if not raw_candidates:
        return None, []

    # Check exact normalized business name match before scoring ambiguities.
    norm_exact = [c_name for c_name, _ in raw_candidates if _normalize_business_name(c_name) == norm_q]
    if len(norm_exact) == 1:
        return norm_exact[0], []

    scored: list[tuple[str, float]] = []
    for c_name, pg_sim in raw_candidates:
        c_norm = _normalize_business_name(c_name) or c_name.casefold()
        py_sim = difflib.SequenceMatcher(None, norm_q, c_norm).ratio()
        scored.append((c_name, max(pg_sim, py_sim)))
    scored.sort(key=lambda pair: (-pair[1], pair[0]))

    top_name, top_sim = scored[0]
    if len(scored) == 1:
        return (top_name, []) if top_sim >= 0.50 else (None, [])
    second_sim = scored[1][1]
    if top_sim >= 0.65 and (top_sim - second_sim) >= 0.12:
        return top_name, []
    return None, [c[0] for c in scored[:5]]


def _score_group_match(raw_group: str, candidate: str) -> float:
    q = raw_group.strip().casefold()
    c = candidate.strip().casefold()
    if not q or not c:
        return 0.0
    if q == c:
        return 1.0
    q_words = re.findall(r"[a-z0-9]+", q)
    c_words = re.findall(r"[a-z0-9]+", c)
    if not q_words or not c_words:
        return 0.0
    # Word-by-word best score handles abbreviations like "fix asset" -> "fixed assets" and "debetor" -> "debtors".
    word_scores: list[float] = []
    for qw in q_words:
        best_w = 0.0
        for cw in c_words:
            if qw == cw or (len(qw) >= 3 and cw.startswith(qw)) or cw.rstrip("s") == qw.rstrip("s"):
                best_w = max(best_w, 0.92)
            else:
                best_w = max(best_w, difflib.SequenceMatcher(None, qw, cw).ratio())
        word_scores.append(best_w)
    avg_word = sum(word_scores) / len(word_scores)
    whole = difflib.SequenceMatcher(None, q, c).ratio()
    return max(whole, avg_word if len(q_words) == len(c_words) or min(word_scores) >= 0.72 else whole)


async def _resolve_ledger_group(ro_db: AsyncSession, raw_group: str) -> str | None:
    term = raw_group.strip()
    if not term:
        return None
    rows = (
        await ro_db.execute(
            text("SELECT DISTINCT parent_group, group_lineage FROM dim_tally_ledgers WHERE is_deleted = FALSE")
        )
    ).all()
    groups: set[str] = set()
    for pgroup, lineage in rows:
        if pgroup and str(pgroup).strip():
            groups.add(str(pgroup).strip().casefold())
        if lineage:
            for part in str(lineage).split("|"):
                if part.strip():
                    groups.add(part.strip().casefold())
    if not groups:
        return None
    low = term.casefold()
    if low in groups:
        return low
    scored = sorted(((g, _score_group_match(low, g)) for g in groups), key=lambda x: (-x[1], x[0]))
    if scored and scored[0][1] >= 0.72:
        return scored[0][0]
    return None


async def resolve_entities(
    ro_db: AsyncSession,
    query: SemanticQuery,
) -> tuple[SemanticQuery, dict[str, Any] | None, list[dict[str, str]]]:
    """Resolve party_name/item_name/ledger_group filters via pg_trgm + fuzzystrmatch."""
    table_by_field = {
        "party_name": "dim_tally_ledgers",
        "item_name": "dim_tally_stock_items",
    }
    opposite_field = {"item_name": "party_name", "party_name": "item_name"}
    allowed_filters = DATASET_SPECS[query.dataset]["filters"]
    updated_filters: list[SemanticFilter] = []
    resolutions: list[dict[str, str]] = []
    for flt in query.filters:
        if flt.field in ("ledger_group", "parent_group") and query.dataset == "ledger_balances":
            if flt.op == "eq" and flt.value:
                resolved_grp = await _resolve_ledger_group(ro_db, flt.value)
                if resolved_grp and resolved_grp.casefold() != flt.value.strip().casefold():
                    resolutions.append({"field": flt.field, "query": flt.value, "matched": resolved_grp})
                updated_filters.append(flt.model_copy(update={"value": resolved_grp or flt.value}))
                continue
        table = table_by_field.get(flt.field)
        if not table or flt.op not in ("eq", "in"):
            updated_filters.append(flt)
            continue
        if flt.op == "eq" and flt.value:
            resolved, ambiguous = await _resolve_one_entity(ro_db, table, flt.value)
            if ambiguous:
                return query, {"needs_clarification": True, "field": flt.field, "query": flt.value, "candidates": ambiguous}, resolutions
            if resolved is None:
                alt_field = opposite_field[flt.field]
                if alt_field in allowed_filters:
                    alt_resolved, alt_ambiguous = await _resolve_one_entity(ro_db, table_by_field[alt_field], flt.value)
                    if alt_ambiguous:
                        return query, {"needs_clarification": True, "field": alt_field, "query": flt.value, "candidates": alt_ambiguous}, resolutions
                    if alt_resolved is not None:
                        resolutions.append({"field": alt_field, "query": flt.value, "matched": alt_resolved})
                        updated_filters.append(SemanticFilter(field=alt_field, op="eq", value=alt_resolved))
                        continue
            if resolved and resolved.casefold() != flt.value.strip().casefold():
                resolutions.append({"field": flt.field, "query": flt.value, "matched": resolved})
            updated_filters.append(flt.model_copy(update={"value": resolved or flt.value}))
        elif flt.op == "in" and flt.values:
            resolved_vals: list[str] = []
            for raw_v in flt.values:
                resolved, ambiguous = await _resolve_one_entity(ro_db, table, raw_v)
                if ambiguous:
                    return query, {"needs_clarification": True, "field": flt.field, "query": raw_v, "candidates": ambiguous}, resolutions
                if resolved and resolved.casefold() != raw_v.strip().casefold():
                    resolutions.append({"field": flt.field, "query": raw_v, "matched": resolved})
                resolved_vals.append(resolved or raw_v)
            updated_filters.append(flt.model_copy(update={"values": list(dict.fromkeys(resolved_vals))}))
    return query.model_copy(update={"filters": updated_filters}), None, resolutions


async def execute_semantic_query(
    organization_id: str,
    company_id: str,
    query: SemanticQuery,
    *,
    today_date: str | None = None,
) -> dict[str, Any]:
    """Execute a SemanticQuery cleanly inside philixa_analytics_ro FORCE RLS session."""
    async with analytics_session(organization_id, company_id) as ro_db:
        wm = await ro_db.scalar(select(TallySyncWatermark))
        if query.dataset in MASTER_DATASETS:
            ready = wm is not None and (wm.masters_synced_at is not None or wm.last_synced_at is not None)
        else:
            ready = wm is not None and wm.last_synced_at is not None
        if not ready:
            return {"warehouse_ready": False, "reason": "not_synced"}
        assert wm is not None
        synced_ts = wm.last_synced_at or wm.masters_synced_at

        resolved_query, clarification, resolutions = await resolve_entities(ro_db, query)
        if clarification is not None:
            return {
                "warehouse_ready": True,
                "needs_clarification": True,
                **clarification,
                "watermark": {
                    "last_synced_at": synced_ts.isoformat() if synced_ts else None,
                    "last_master_alter_id": wm.last_master_alter_id,
                    "last_voucher_alter_id": wm.last_voucher_alter_id,
                },
            }

        sql, params, eff_dims, forced_unit = compile_semantic_query(resolved_query, today_date=today_date)
        result = await ro_db.execute(text(sql), params)
        raw_rows = result.mappings().all()

    rows: list[dict[str, Any]] = []
    metric_totals: dict[str, Decimal] = {m: Decimal("0") for m in resolved_query.metrics if m not in ("avg_rate",)}
    units_seen: set[str] = set()

    for r in raw_rows:
        item: dict[str, Any] = {}
        for d in eff_dims:
            val = r[f"dim_{d}"]
            if isinstance(val, Decimal):
                val = str(val.normalize() if val == val.to_integral() else val.quantize(Decimal("0.01")))
            if d == "unit" and val:
                units_seen.add(str(val))
            item[d] = val
        for m in resolved_query.metrics:
            raw_m = r[f"met_{m}"]
            dec_m = Decimal(str(raw_m or 0))
            if m in CURRENCY_METRICS:
                dec_m = dec_m.quantize(Decimal("0.01"))
            elif m in QTY_METRICS:
                dec_m = dec_m.quantize(Decimal("0.0001"))
            elif m == "voucher_count":
                dec_m = Decimal(int(dec_m))
            item[m] = str(dec_m)
            if m in metric_totals:
                metric_totals[m] += dec_m
        rows.append(item)

    mixed_unit_split = len(units_seen) > 1
    safe_totals: dict[str, str] = {}
    for m, total_val in metric_totals.items():
        if m in QTY_METRICS and mixed_unit_split:
            # Never sum incompatible units like bags + Nos into one headline quantity.
            continue
        safe_totals[m] = str(total_val)

    return {
        "warehouse_ready": True,
        "needs_clarification": False,
        "entity_resolutions": resolutions,
        "query": resolved_query.model_dump(mode="json"),
        "dimensions": eff_dims,
        "metrics": list(resolved_query.metrics),
        "rows": rows,
        "totals": safe_totals,
        "units": sorted(units_seen),
        "mixed_unit_split": mixed_unit_split,
        "forced_unit_split": forced_unit,
        "watermark": {
            "last_synced_at": synced_ts.isoformat() if synced_ts else None,
            "last_master_alter_id": wm.last_master_alter_id,
            "last_voucher_alter_id": wm.last_voucher_alter_id,
        },
    }


async def get_company_gst_profile_warehouse(
    organization_id: str,
    company_id: str,
) -> dict[str, Any] | None:
    """Read company GST activation & TaxUnit GSTINs under FORCE RLS."""
    async with analytics_session(organization_id, company_id) as ro_db:
        wm = await ro_db.scalar(select(TallySyncWatermark))
        if wm is None or (wm.masters_synced_at is None and wm.last_synced_at is None):
            return None
        return {
            "is_gst_on": wm.is_gst_on,
            "company_gstin": wm.company_gstin,
            "company_state": wm.company_state,
            "company_country": wm.company_country,
            "books_from": wm.books_from.isoformat() if wm.books_from else None,
            "gst_registrations": wm.gst_registrations or [],
        }


async def resolve_ledger_fuzzy(
    organization_id: str,
    company_id: str,
    raw_name: str,
) -> dict[str, Any]:
    """Resolve one ledger via pg_trgm + fuzzystrmatch inside FORCE RLS for 0-row MCP fallbacks & history."""
    async with analytics_session(organization_id, company_id) as ro_db:
        wm = await ro_db.scalar(select(TallySyncWatermark))
        if wm is None or (wm.masters_synced_at is None and wm.last_synced_at is None):
            return {"warehouse_ready": False}
        matched, candidates = await _resolve_one_entity(ro_db, "dim_tally_ledgers", raw_name)
        if candidates:
            return {"warehouse_ready": True, "ambiguous": True, "candidates": candidates}
        if not matched:
            return {"warehouse_ready": True, "matched": None}
        led = await ro_db.scalar(
            select(DimTallyLedger).where(DimTallyLedger.is_deleted.is_(False), DimTallyLedger.name == matched)
        )
        if led is None:
            return {"warehouse_ready": True, "matched": None}
        return {
            "warehouse_ready": True,
            "ambiguous": False,
            "matched": {
                "name": led.name,
                "parent_group": led.parent_group,
                "gstin": led.gstin,
                "gst_registration_type": led.gst_registration_type,
                "state": led.state,
                "closing_balance": str(led.closing_balance),
            },
            "synced_at": (wm.last_synced_at or wm.masters_synced_at).isoformat() if (wm.last_synced_at or wm.masters_synced_at) else None,
        }


async def get_nearest_voucher_dates(
    organization_id: str,
    company_id: str,
    target_iso: str,
) -> dict[str, Any] | None:
    """Return optional/cancelled count on target_iso and nearest posted active voucher dates."""
    target_date = date.fromisoformat(target_iso)
    async with analytics_session(organization_id, company_id) as ro_db:
        wm = await ro_db.scalar(select(TallySyncWatermark))
        if wm is None or wm.last_synced_at is None:
            return None
        row = (
            await ro_db.execute(
                text(
                    "SELECT "
                    "COUNT(*) FILTER (WHERE is_deleted = FALSE AND voucher_date = :d AND (is_optional = TRUE OR is_cancelled = TRUE)) AS inactive_on_day, "
                    "MAX(voucher_date) FILTER (WHERE is_deleted = FALSE AND is_optional = FALSE AND is_cancelled = FALSE AND voucher_date < :d) AS prev_date, "
                    "MIN(voucher_date) FILTER (WHERE is_deleted = FALSE AND is_optional = FALSE AND is_cancelled = FALSE AND voucher_date > :d) AS next_date "
                    "FROM fact_tally_vouchers"
                ),
                {"d": target_date},
            )
        ).first()
        if row is None:
            return None
        return {
            "inactive_on_day": int(row[0] or 0),
            "prev_date": row[1].isoformat() if row[1] else None,
            "next_date": row[2].isoformat() if row[2] else None,
        }
