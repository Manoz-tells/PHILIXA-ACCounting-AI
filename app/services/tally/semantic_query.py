"""Universal typed SemanticQuery DSL, pg_trgm entity resolution, and parameterized PostgreSQL compiler."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
import logging
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tally_warehouse import TallySyncWatermark
from app.services.routing.intent_router import TimePeriod, resolve_time_period
from app.services.tally.tally_warehouse_sync import analytics_session

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

DatasetName = Literal[
    "purchase_items",
    "sales_items",
    "vouchers",
    "ledger_balances",
    "stock_balances",
    "bills_outstanding",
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
        },
        "filters": {
            "party_name": "LOWER(l.name)",
            "parent_group": "LOWER(COALESCE(l.parent_group, ''))",
            "ledger_group": "LOWER(COALESCE(l.parent_group, ''))",
            "is_supplier": "l.is_supplier",
            "is_customer": "l.is_customer",
        },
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
        if flt.op == "eq":
            params[pname] = _coerce_filter_param(flt.field, flt.value or "")
            where_parts.append(f"{col_expr} = :{pname}")
        elif flt.op == "gte":
            params[pname] = _coerce_filter_param(flt.field, flt.value or "")
            where_parts.append(f"{col_expr} >= :{pname}")
        elif flt.op == "lte":
            params[pname] = _coerce_filter_param(flt.field, flt.value or "")
            where_parts.append(f"{col_expr} <= :{pname}")
        elif flt.op == "in":
            ph_list: list[str] = []
            for jdx, raw_v in enumerate(flt.values or []):
                sub_p = f"{pname}_{jdx}"
                params[sub_p] = _coerce_filter_param(flt.field, raw_v)
                ph_list.append(f":{sub_p}")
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

    fuzzy_sql = text(
        f"SELECT name, similarity(lower(name), lower(:q)) AS sim "
        f"FROM {table_name} "
        "WHERE is_deleted = FALSE AND (similarity(lower(name), lower(:q)) >= 0.30 OR lower(name) LIKE '%' || lower(:q) || '%') "
        "ORDER BY sim DESC, name ASC LIMIT 5"
    )
    candidates = [(r[0], float(r[1])) for r in (await ro_db.execute(fuzzy_sql, {"q": term})).all()]
    if not candidates:
        return None, []
    if len(candidates) == 1:
        return candidates[0][0], []
    top_name, top_sim = candidates[0]
    second_sim = candidates[1][1]
    if top_sim >= 0.72 and (top_sim - second_sim) >= 0.15:
        return top_name, []
    return None, [c[0] for c in candidates]


async def resolve_entities(
    ro_db: AsyncSession,
    query: SemanticQuery,
) -> tuple[SemanticQuery, dict[str, Any] | None]:
    """Resolve party_name/item_name filters via pg_trgm with cross-field DB correction."""
    table_by_field = {
        "party_name": "dim_tally_ledgers",
        "item_name": "dim_tally_stock_items",
    }
    opposite_field = {"item_name": "party_name", "party_name": "item_name"}
    allowed_filters = DATASET_SPECS[query.dataset]["filters"]
    updated_filters: list[SemanticFilter] = []
    for flt in query.filters:
        table = table_by_field.get(flt.field)
        if not table or flt.op not in ("eq", "in"):
            updated_filters.append(flt)
            continue
        if flt.op == "eq" and flt.value:
            resolved, ambiguous = await _resolve_one_entity(ro_db, table, flt.value)
            if ambiguous:
                return query, {"needs_clarification": True, "field": flt.field, "query": flt.value, "candidates": ambiguous}
            if resolved is None:
                alt_field = opposite_field[flt.field]
                if alt_field in allowed_filters:
                    alt_resolved, alt_ambiguous = await _resolve_one_entity(ro_db, table_by_field[alt_field], flt.value)
                    if alt_ambiguous:
                        return query, {"needs_clarification": True, "field": alt_field, "query": flt.value, "candidates": alt_ambiguous}
                    if alt_resolved is not None:
                        updated_filters.append(SemanticFilter(field=alt_field, op="eq", value=alt_resolved))
                        continue
            updated_filters.append(flt.model_copy(update={"value": resolved or flt.value}))
        elif flt.op == "in" and flt.values:
            resolved_vals: list[str] = []
            for raw_v in flt.values:
                resolved, ambiguous = await _resolve_one_entity(ro_db, table, raw_v)
                if ambiguous:
                    return query, {"needs_clarification": True, "field": flt.field, "query": raw_v, "candidates": ambiguous}
                resolved_vals.append(resolved or raw_v)
            updated_filters.append(flt.model_copy(update={"values": list(dict.fromkeys(resolved_vals))}))
    return query.model_copy(update={"filters": updated_filters}), None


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
        if wm is None or wm.last_synced_at is None:
            return {"warehouse_ready": False, "reason": "not_synced"}

        resolved_query, clarification = await resolve_entities(ro_db, query)
        if clarification is not None:
            return {
                "warehouse_ready": True,
                "needs_clarification": True,
                **clarification,
                "watermark": {
                    "last_synced_at": wm.last_synced_at.isoformat(),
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
        "query": resolved_query.model_dump(mode="json"),
        "dimensions": eff_dims,
        "metrics": list(resolved_query.metrics),
        "rows": rows,
        "totals": safe_totals,
        "units": sorted(units_seen),
        "mixed_unit_split": mixed_unit_split,
        "forced_unit_split": forced_unit,
        "watermark": {
            "last_synced_at": wm.last_synced_at.isoformat(),
            "last_master_alter_id": wm.last_master_alter_id,
            "last_voucher_alter_id": wm.last_voucher_alter_id,
        },
    }
