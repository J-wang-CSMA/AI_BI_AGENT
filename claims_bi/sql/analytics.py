"""Compile claims questions to replayable DuckDB SQL at the requested business grain."""

from datetime import date, timedelta
from calendar import monthrange

from ..domain.business import DECISION_PRECEDENCE, MONEY_SCALE, SNAPSHOT_ORDER
from .money_sql import mean_amount, valued_claims
from ..agent.plan import DimensionFilter, MONEY_METRICS, TIME_DIMENSIONS, Plan


def _literal(value: str) -> str:
    """Quote one SQL string value, including any embedded apostrophes."""
    if "\x00" in value:
        raise ValueError("Filter values cannot contain a null character.")
    return "'" + value.replace("'", "''") + "'"


def _date(value: date) -> str:
    """Write a typed DuckDB date literal."""
    return f"DATE '{value.isoformat()}'"


def _month_start(value: date, offset: int = 0) -> date:
    """Return the first day of the month after shifting by a signed month count."""
    year, month = divmod(value.year * 12 + value.month - 1 + offset, 12)
    return date(year, month + 1, 1)


def _floor(value: date, grain: str) -> date:
    """Return the first calendar day of the reporting bucket."""
    if grain == "day":
        return value
    if grain == "week":
        return value - timedelta(days=value.weekday())
    month = {"month": value.month, "quarter": (value.month - 1) // 3 * 3 + 1, "year": 1}[grain]
    return date(value.year, month, 1)


def _step(value: date, grain: str, count: int = 1) -> date:
    """Shift calendar dates and clamp a missing day, such as February 29, to month end."""
    if grain == "day":
        return value + timedelta(days=count)
    if grain == "week":
        return value + timedelta(weeks=count)
    first = _month_start(value, {"month": 1, "quarter": 3, "year": 12}[grain] * count)
    return first.replace(day=min(value.day, monthrange(first.year, first.month)[1]))


def period_bounds(plan: Plan, as_of: date) -> tuple[date | None, date]:
    """Compute an inclusive lower bound and exclusive upper bound from the supplied clock."""
    tomorrow = as_of + timedelta(days=1)
    if plan.period == "all":
        return None, tomorrow
    if plan.period == "rolling_days":
        return tomorrow - timedelta(days=plan.periods), tomorrow
    if plan.period == "explicit":
        lower = date.fromisoformat(plan.start_date)
        last_day = min(as_of, date.fromisoformat(plan.end_date))
        return lower, last_day + timedelta(days=1)
    grain = plan.period.removeprefix("last_").removesuffix("s").removesuffix("_to_date")
    boundary = _floor(as_of, grain)
    if plan.period.startswith("last_"):
        return _step(boundary, grain, -plan.periods), boundary
    return boundary, tomorrow


def baseline_bounds(plan: Plan, as_of: date) -> tuple[date, date]:
    """Resolve the comparison window with the same inclusive reference date as the current window."""
    start, end = period_bounds(plan, as_of)
    if start is None or start >= end:
        raise ValueError("Period comparisons need an observable current window.")
    if plan.comparison == "explicit":
        baseline_start = date.fromisoformat(plan.baseline_start_date)
        baseline_end = min(as_of, date.fromisoformat(plan.baseline_end_date)) + timedelta(days=1)
        if baseline_start >= baseline_end:
            raise ValueError("The baseline period starts after the reference date.")
        return baseline_start, baseline_end
    if plan.comparison == "previous_year":
        prior = _step(start, "year", -1)
        if start.day == end.day == 1:
            return prior, _step(end, "year", -1)
        prior_last = _step(end - timedelta(days=1), "year", -1)
        return prior, prior_last + timedelta(days=1)
    if plan.comparison != "previous_period":
        raise ValueError("Select a baseline period for this comparison.")
    if plan.period.endswith("_to_date"):
        grain = plan.period.removesuffix("_to_date")
        prior = _step(start, grain, -1)
        return prior, min(start, prior + (end - start))
    if start.day == end.day == 1 and plan.period in {
        "last_months",
        "last_quarters",
        "last_years",
        "explicit",
    }:
        months = (end.year - start.year) * 12 + end.month - start.month
        return _month_start(start, -months), start
    return start - (end - start), start


REGISTRY = {
    "providers": ("provider", "p", "provider_id"),
    "doctors": ("doctor", "d", "doctor_id"),
    "drugs": ("drug", "g", "drug_id"),
    "diagnoses": ("ref_icd", "i", "icd_id"),
}
DIMENSION_SQL = {
    "country": "NULLIF(UPPER(TRIM(p.country_code)), '')",
    "provider": "NULLIF(TRIM(p.name), '')",
    "provider_type": "pt.label",
    "region": "pr.label",
    "diagnosis": "NULLIF(TRIM(i.icd_code), '')",
    "specialty": "sp.label",
    "visit_type": "vt.label",
    "status": "c.effective_status",
    "drug": "NULLIF(TRIM(g.name), '')",
    "drug_type": "dt.label",
    "doctor": "NULLIF(TRIM(d.name), '')",
    "currency": "NULLIF(UPPER(TRIM(c.currency_code)), '')",
}
IDENTITY = {"provider": "p.provider_id", "doctor": "d.doctor_id", "drug": "g.drug_id"}
EVENT_COLUMN = {"approval": "approved_on", "rejection": "rejected_on", "void": "voided_on"}
PROVIDER_DIMENSIONS = {"country", "provider", "provider_type", "region"}
DOCTOR_DIMENSIONS = {"doctor", "specialty"}
DRUG_DIMENSIONS = {"drug", "drug_type"}
LOOKUPS = {
    "provider_type": ("pt", "PROVIDER_TYPE", "p.type", True),
    "region": ("pr", "PROVIDER_REGION", "p.region", False),
    "specialty": ("sp", "SPECIALTY", "d.specialty", True),
    "visit_type": ("vt", "VISIT_TYPE", "c.visit_type", True),
    "drug_type": ("dt", "DRUG_TYPE", "g.type", True),
}


def _lookup(table_alias: str, category: str, source: str, numeric: bool = True) -> str:
    """Join a single description per typed code, normalising zero-padded numeric keys."""

    def normalized(column: str) -> str:
        """Compare numeric codes independently of padding and text codes independently of case."""
        return f"TRY_CAST({column} AS BIGINT)" if numeric else f"UPPER(TRIM({column}))"

    return (
        f"LEFT JOIN (SELECT {normalized('value')} AS code, MIN(NULLIF(TRIM(descr), '')) AS label "
        f"FROM lookup WHERE type = '{category}' GROUP BY 1) {table_alias} "
        f"ON {table_alias}.code = {normalized(source)}"
    )


def _joins(dimensions: set[str], source: str) -> list[str]:
    """Include the registry relations needed for the requested population and grouping."""
    joins = []
    if source == "claims":
        if dimensions & PROVIDER_DIMENSIONS:
            joins.append("LEFT JOIN provider p ON p.provider_id = c.provider_id")
        if dimensions & DOCTOR_DIMENSIONS:
            joins.append(
                "LEFT JOIN doctor d ON d.doctor_id = TRY_CAST(NULLIF(TRIM(c.doctor_id), '') AS BIGINT)"
            )
        if "diagnosis" in dimensions:
            joins.extend(
                [
                    "LEFT JOIN claim_diagnosis dx ON dx.claim_id = c.claim_id",
                    "LEFT JOIN ref_icd i ON i.icd_id = dx.icd_id",
                ]
            )
        if dimensions & DRUG_DIMENSIONS:
            joins.extend(
                [
                    "LEFT JOIN claim_drug cd ON cd.claim_id = c.claim_id",
                    "LEFT JOIN drug g ON g.drug_id = cd.drug_id",
                ]
            )
    for dimension, lookup in LOOKUPS.items():
        if dimension in dimensions:
            joins.append(_lookup(*lookup))
    return joins


def _dimension_filter(item: DimensionFilter, expression: str) -> str:
    """Match labels and source codes, including any recorded description of an ICD code."""
    if item.no_matches:
        return "TRUE" if item.exclude else "FALSE"
    values = [value.strip().lower() for value in item.values]
    literals = ", ".join(map(_literal, values))
    matches = [f"LOWER(COALESCE({expression}, 'Unknown')) IN ({literals})"]
    if item.dimension in IDENTITY:
        ids = [_literal(v[4:]) for v in values if v.startswith("@id/")]
        if ids:
            matches.append(
                f"LOWER(CAST({IDENTITY[item.dimension]} AS VARCHAR)) IN (" + ", ".join(ids) + ")"
            )
    if item.dimension in LOOKUPS:
        _, _, key, numeric = LOOKUPS[item.dimension]
        if numeric:
            codes = [
                value.lstrip("0") or "0" for value in values if value.isascii() and value.isdecimal()
            ]
            if codes:
                normalized = f"CAST(TRY_CAST({key} AS BIGINT) AS VARCHAR)"
                matches.append(f"{normalized} IN (" + ", ".join(map(_literal, codes)) + ")")
        else:
            matches.append(f"LOWER(TRIM({key})) IN ({literals})")
    elif item.dimension == "diagnosis":
        matches.append(
            "EXISTS (SELECT 1 FROM ref_icd alt "
            f"WHERE NULLIF(TRIM(alt.icd_code), '') = {expression} AND LOWER(TRIM(alt.descr)) IN ({literals}))"
        )
    predicate = "(" + " OR ".join(matches) + ")"
    return f"NOT COALESCE({predicate}, FALSE)" if item.exclude else predicate


def _linked_claim_filter(item: DimensionFilter) -> str:
    """Test membership of a claim independently of the links later used to group it."""
    positive = item.model_copy(update={"exclude": False})
    condition = _linked_membership([positive])
    return f"NOT {condition}" if item.exclude else condition


def _linked_membership(items: list[DimensionFilter]) -> str:
    """Require one diagnosis or medication row that satisfies every predicate in its group."""
    if items[0].dimension == "diagnosis":
        table, alias = "claim_diagnosis", "dx"
        join = "LEFT JOIN ref_icd i ON i.icd_id = dx.icd_id"
    else:
        table, alias = "claim_drug", "cd"
        join = "LEFT JOIN drug g ON g.drug_id = cd.drug_id"
        if any(item.dimension == "drug_type" for item in items):
            join += " " + _lookup(*LOOKUPS["drug_type"])
    match = " AND ".join(_dimension_filter(item, DIMENSION_SQL[item.dimension]) for item in items)
    condition = (
        f"EXISTS (SELECT 1 FROM {table} {alias} {join} WHERE {alias}.claim_id = c.claim_id AND {match})"
    )
    if all(any(value.strip().lower() == "unknown" for value in item.values) for item in items):
        condition = f"({condition} OR NOT EXISTS (SELECT 1 FROM {table} linked WHERE linked.claim_id = c.claim_id))"
    return condition


def _population_predicates(plan: Plan) -> tuple[list[str], set[str]]:
    """Separate claim eligibility from the drug or diagnosis labels shown in each group."""
    joined = set(plan.dimensions)
    predicates = []
    linked = {"diagnosis", *DRUG_DIMENSIONS}
    group_filters = []
    for item in plan.filters:
        if plan.source != "claims" or item.dimension not in linked:
            joined.add(item.dimension)
            predicates.append(_dimension_filter(item, DIMENSION_SQL[item.dimension]))
        elif item.exclude:
            predicates.append(_linked_claim_filter(item))
        else:
            group_filters.append(item)

    for family in (DRUG_DIMENSIONS, {"diagnosis"}):
        positive = [item for item in group_filters if item.dimension in family]
        if not positive:
            continue
        if plan.linked_filter_scope == "same_link":
            predicates.append(_linked_membership(positive))
        elif plan.whole_claim_links or plan.linked_filter_scope == "same_claim":
            predicates.extend(_linked_claim_filter(item) for item in positive)
        if plan.whole_claim_links or (plan.linked_filter_scope and not joined & family):
            continue
        joined.update(item.dimension for item in positive)
        conditions = [_dimension_filter(item, DIMENSION_SQL[item.dimension]) for item in positive]
        conjunction = " OR " if plan.linked_display_scope == "any_condition" else " AND "
        predicates.append("(" + conjunction.join(conditions) + ")")
    return predicates, joined


def _snapshot(plan: Plan, dimensions: set[str], cutoff: str, money: bool) -> tuple[list[str], str]:
    """Choose the latest visible version before applying the requested business filters."""
    fields = ["claim_id"]
    if dimensions & PROVIDER_DIMENSIONS:
        fields.append("provider_id")
    if dimensions & DOCTOR_DIMENSIONS:
        fields.append("doctor_id")
    if "visit_type" in dimensions:
        fields.append("visit_type")
    if money or "currency" in dimensions:
        fields.append("currency_code")
    if money:
        fields.extend(["currency_rate", "claim_amt"])
    if plan.date_basis == "visit" or "visit_count" in plan.calculation_metrics:
        fields.append("visit_date")
    need_status = plan.status != "all" or "status" in dimensions
    basis_column = EVENT_COLUMN.get(plan.date_basis)
    timestamps = list(EVENT_COLUMN.values()) if need_status else ([basis_column] if basis_column else [])
    selected = fields + [f"CASE WHEN {col} < {cutoff} THEN {col} END AS {col}" for col in timestamps]
    order = ", ".join(f"{col} DESC NULLS LAST" for col in SNAPSHOT_ORDER)
    ctes = [
        "latest AS (\n  SELECT " + ", ".join(selected) + f"\n  FROM claim WHERE loaded_at < {cutoff}\n"
        f"  QUALIFY ROW_NUMBER() OVER (PARTITION BY claim_id ORDER BY {order}) = 1\n)"
    ]
    if not need_status:
        return ctes, "latest"
    cases = " ".join(f"WHEN {state}_on THEN '{state}'" for state in DECISION_PRECEDENCE)
    status = f"CASE GREATEST(approved_on, rejected_on, voided_on) {cases} ELSE 'pending' END"
    ctes.append(
        "decisions AS (\n  SELECT "
        + ", ".join(fields + timestamps)
        + f", {status} AS effective_status\n  FROM latest\n)"
    )
    return ctes, "decisions"


def _dates_condition(column: str, start: date | None, end: date) -> str:
    """Filter timestamps on a half-open activity interval."""
    upper = f"{column} < {_date(end)}"
    return f"{column} >= {_date(start)} AND {upper}" if start else upper


def _add_spine(
    ctes: list[str],
    grain: str,
    countries: list[str],
    start: date,
    end: date,
) -> None:
    """Add explicit month, quarter or year buckets, including empty periods and countries."""
    current = _floor(start, grain) if start < end else end
    dates = []
    while current < end:
        dates.append(f"({_date(current)})")
        if len(dates) > 1200:
            raise ValueError("The requested time series exceeds 1,200 periods.")
        current = _step(current, grain)
    if dates:
        ctes.append(f"calendar({grain}) AS (VALUES " + ", ".join(dates) + ")")
    else:
        ctes.append(f"calendar({grain}) AS (SELECT CAST(NULL AS DATE) WHERE FALSE)")
    if countries:
        values = ", ".join("(CAST(NULL AS VARCHAR))" if code == "Unknown" else f"({_literal(code)})" for code in countries)
        ctes.extend(
            [
                f"countries(country) AS (VALUES {values})",
                f"grid AS (SELECT calendar.{grain}, countries.country FROM calendar CROSS JOIN countries)",
            ]
        )


def _units(
    plan: Plan, as_of: date, dimensions: set[str], countries: list[str],
    memberships: list[list[DimensionFilter]] | None = None,
) -> tuple[list[str], list[str]]:
    """Reduce dimension and line-item joins to one row per claim or registry entity in each group."""
    start, end = period_bounds(plan, as_of)
    cutoff = _date(as_of + timedelta(days=1))
    money = bool(set(plan.calculation_metrics) & MONEY_METRICS)
    ctes = []
    predicates = [_linked_membership(items) for items in memberships or []]
    joins = []
    date_column = "c.visit_date"
    if plan.source == "claims":
        ctes, base = _snapshot(plan, dimensions, cutoff, money)
        if money:
            ctes.extend(valued_claims(base))
            base = "valued"
        from_sql, identity = f"{base} c", "c.claim_id"
        if plan.status != "all":
            predicates.append(f"c.effective_status = '{plan.status}'")
        if plan.date_basis.endswith("_event"):
            event = EVENT_COLUMN[plan.date_basis.removesuffix("_event")]
            ctes.append(
                f"events AS (SELECT DISTINCT claim_id, {event} AS event_time FROM claim "
                f"WHERE loaded_at < {cutoff} AND {_dates_condition(event, start, end)})"
            )
            joins.append("JOIN events e ON e.claim_id = c.claim_id")
            date_column = "e.event_time"
        else:
            if plan.date_basis != "visit":
                date_column = f"c.{EVENT_COLUMN[plan.date_basis]}"
            predicates.append(_dates_condition(date_column, start, end))
    else:
        table, alias, key = REGISTRY[plan.source]
        from_sql, identity = f"{table} {alias}", f"{alias}.{key}"

    expressions = dict(DIMENSION_SQL)
    for grain in dimensions & TIME_DIMENSIONS:
        expressions[grain] = f"CAST(DATE_TRUNC('{grain}', {date_column}) AS DATE)"
    filter_conditions, joined_dimensions = _population_predicates(plan)
    predicates.extend(filter_conditions)
    if countries:
        joined_dimensions.add("country")
    joins.extend(_joins(joined_dimensions, plan.source))
    if countries:
        predicates.append(f"{expressions['country']} IN (" + ", ".join(map(_literal, countries)) + ")")

    details = []
    if "visit_count" in plan.calculation_metrics and plan.date_basis != "visit":
        details.append(f"CASE WHEN c.visit_date < {cutoff} THEN c.claim_id END AS visit_id")
    extra_fields = {}
    for group in plan.dimensions:
        expression = expressions[group]
        if group not in TIME_DIMENSIONS | {"status"}:
            expression = f"CASE WHEN LOWER({expression}) <> 'unknown' THEN {expression} END"
        details.append(f"{expression} AS {group}")
        if group in IDENTITY:
            extra_fields[f"{group}_id"] = (
                f"CASE WHEN {expression} IS NOT NULL THEN {IDENTITY[group]} END"
            )
    details.extend(f"{expression} AS {name}" for name, expression in extra_fields.items())
    if money:
        details.append("c.amount_sgd")
    select = ", ".join([f"{identity} AS unit_id", *details])
    where = "\n  WHERE " + " AND ".join(predicates) if predicates else ""
    join_sql = "".join("\n  " + join for join in joins)
    ctes.append(f"units AS (\n  SELECT DISTINCT {select}\n  FROM {from_sql}{join_sql}{where}\n)")

    return ctes, [*plan.dimensions, *extra_fields]


def _grouped(plan: Plan, keys: list[str], known: str) -> tuple[str, list[str]]:
    """Aggregate distinct analytical units and report the number without a usable SGD amount."""
    metrics = {
        "entity_count": "COUNT(DISTINCT unit_id)",
        "claim_count": "COUNT(DISTINCT unit_id)",
        "visit_count": "COUNT(DISTINCT unit_id)" if plan.date_basis == "visit" else "COUNT(DISTINCT visit_id)",
        "total_amount_sgd": "CASE WHEN COUNT(*) = 0 THEN 0 ELSE SUM(amount_sgd) END",
        "average_amount_sgd": mean_amount(),
    }
    measure_columns = list(plan.metrics)
    aggregates = [f"{metrics[metric]} AS {metric}" for metric in plan.calculation_metrics]
    if set(plan.calculation_metrics) & MONEY_METRICS:
        aggregates.append(
            "COUNT(DISTINCT unit_id) FILTER (WHERE amount_sgd IS NULL) AS missing_fx_claims"
        )
        measure_columns.append("missing_fx_claims")
    group_by = "\n  GROUP BY " + ", ".join(keys) if keys else ""
    group_filter = "\n  WHERE " + known if known else ""
    sql = (
        "grouped AS (\n  SELECT "
        + ", ".join([*keys, *aggregates])
        + f"\n  FROM units{group_filter}{group_by}\n)"
    )
    return sql, measure_columns


def _basic_query(plan: Plan, as_of: date, raw: bool = False,
                 memberships: list[list[DimensionFilter]] | None = None) -> str:
    """Aggregate one population, retaining full precision and nullable group keys for derived measures."""
    groups = plan.dimensions
    dimensions = set(groups) | {item.dimension for item in plan.filters}
    countries = list(dict.fromkeys(code.upper() for code in plan.countries))
    if countries:
        dimensions.add("country")
    if plan.source != "claims" and not dimensions and not raw:
        table, _, key = REGISTRY[plan.source]
        return f"SELECT COUNT(DISTINCT {key}) AS entity_count FROM {table}"

    ctes, keys = _units(plan, as_of, dimensions, countries, memberships)
    named = [key for key in groups if key not in TIME_DIMENSIONS | {"status"}]
    named_rank = plan.source == "claims" and plan.rank != "none" and bool(named)
    known = " AND ".join(f"{name} IS NOT NULL" for name in named) if named_rank else ""
    grouped, measure_columns = _grouped(plan, keys, known)
    ctes.append(grouped)

    start, end = period_bounds(plan, as_of)
    grain = next((dim for dim in groups if dim in TIME_DIMENSIONS), None)
    def country_key(value: str) -> str:
        """Use the same key for an explicit unknown category and an unmatched country."""
        value = value.strip().upper()
        return "Unknown" if value == "UNKNOWN" else value

    country_sets = [{country_key(v) for v in f.values} for f in plan.filters if f.dimension == "country" and not f.exclude]
    if countries:
        country_sets.append(set(countries))
    grid_countries = sorted(set.intersection(*country_sets)) if country_sets else []
    for item in plan.filters:
        if item.dimension == "country" and item.exclude:
            excluded = {country_key(value) for value in item.values}
            grid_countries = [country for country in grid_countries if country not in excluded]
    spine = (
        bool(grain)
        and start is not None
        and plan.rank == "none"
        and (len(groups) == 1 or (set(groups) == {grain, "country"} and grid_countries))
    )
    if spine:
        grid_countries = grid_countries if "country" in groups else []
        _add_spine(ctes, grain, grid_countries, start, end)
        grid = "grid" if grid_countries else "calendar"
        selected = [f"t.{key} AS {key}" for key in keys]
        if "country" in keys and not raw:
            selected[keys.index("country")] = "COALESCE(t.country, 'Unknown') AS country"
        for metric in measure_columns:
            value = f"ROUND(g.{metric}, {MONEY_SCALE})" if metric in MONEY_METRICS and not raw else f"g.{metric}"
            if metric != "average_amount_sgd":
                value = f"CASE WHEN g.{grain} IS NULL THEN 0 ELSE {value} END"
            selected.append(f"{value} AS {metric}")
        on = " AND ".join(f"g.{key} IS NOT DISTINCT FROM t.{key}" for key in groups)
        result = f"SELECT {', '.join(selected)}\nFROM {grid} t LEFT JOIN grouped g ON {on}"
    else:
        selected = []
        for key in keys:
            if key in groups and key not in TIME_DIMENSIONS and not named_rank and not raw:
                selected.append(f"COALESCE(g.{key}, 'Unknown') AS {key}")
            else:
                selected.append(f"g.{key}")
        if "diagnosis" in groups:
            selected.append("icd_labels.diagnosis_description")
        selected.extend(
            f"ROUND(g.{metric}, {MONEY_SCALE}) AS {metric}" if metric in MONEY_METRICS and not raw else f"g.{metric}"
            for metric in measure_columns
        )
        if named_rank:
            coverage = [f"COUNT(DISTINCT unit_id) FILTER (WHERE NOT ({known})) AS unmatched_claims"]
            selected.append("coverage.unmatched_claims")
            if set(plan.calculation_metrics) & MONEY_METRICS:
                coverage.append(
                    "COUNT(DISTINCT unit_id) FILTER (WHERE amount_sgd IS NULL) AS population_missing_fx_claims"
                )
                selected.append("coverage.population_missing_fx_claims")
            ctes.append("coverage AS (SELECT " + ", ".join(coverage) + " FROM units)")
        result = "SELECT " + ", ".join(selected)
        if named_rank:
            match = f"g.{plan.sorting_measure} IS NOT NULL" if plan.sorting_measure in MONEY_METRICS else "TRUE"
            result += f"\nFROM coverage LEFT JOIN grouped g ON {match}"
        else:
            result += "\nFROM grouped g"
        if "diagnosis" in groups:
            result += (
                "\nLEFT JOIN (SELECT NULLIF(TRIM(icd_code), '') AS code, "
                "MIN(NULLIF(TRIM(descr), '')) AS diagnosis_description FROM ref_icd GROUP BY 1) icd_labels "
                "ON icd_labels.code = g.diagnosis"
            )
    order = []
    if plan.rank != "none":
        direction = "DESC" if plan.rank == "top" else "ASC"
        order.append(f"g.{plan.sorting_measure} {direction} NULLS LAST")
    order.extend(keys)
    if order and not raw:
        result += "\nORDER BY " + ", ".join(order)
    if plan.rank != "none":
        result += f"\nLIMIT {plan.limit}"
    return "WITH " + ",\n".join(ctes) + "\n" + result


def compile_query(plan: Plan, as_of: date) -> str:
    """Return one replayable SQL statement for a simple or comparative business question."""
    plan.validate_query()
    if plan.comparison != "none" or plan.share or plan.rank_within:
        from .comparative import compile_analysis

        return compile_analysis(plan, as_of)
    return _basic_query(plan, as_of)
