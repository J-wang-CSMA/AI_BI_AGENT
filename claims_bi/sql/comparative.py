"""Compare populations using the same claim grain as ordinary claims measures."""

from datetime import date, timedelta

from ..domain.business import MONEY_SCALE
from .money_sql import percentage
from .analytics import (
    IDENTITY,
    _basic_query,
    _date,
    _floor,
    _grouped,
    _units,
    baseline_bounds,
    period_bounds,
)
from ..agent.plan import MONEY_METRICS, TIME_DIMENSIONS, DimensionFilter, Plan


def _keys(dimensions: list[str]) -> list[str]:
    """Keep registry identities alongside names so identically named entities stay distinct."""
    return [*dimensions, *(f"{dim}_id" for dim in dimensions if dim in IDENTITY)]


def _equal_keys(keys: list[str], left: str, right: str) -> list[str]:
    """Match corresponding groups, including unknown categories."""
    return [f"{left}.{key} IS NOT DISTINCT FROM {right}.{key}" for key in keys]


def _display(key: str, expression: str, dimensions: list[str]) -> str:
    """Name a reported grouping column and label unmatched categories."""
    if key in dimensions and key not in TIME_DIMENSIONS:
        expression = f"COALESCE({expression}, 'Unknown')"
    return f"{expression} AS {key}"


def _metric(metric: str, expression: str, alias: str) -> str:
    """Round monetary results to cents at the display boundary."""
    if metric in MONEY_METRICS:
        expression = f"ROUND({expression}, {MONEY_SCALE})"
    return f"{expression} AS {alias}"


def _absent_as_zero(metric: str, alias: str) -> str:
    """An absent group has a count and total of zero. Its average cannot be calculated."""
    if metric == "average_amount_sgd":
        return f"{alias}.{metric}"
    return f"CASE WHEN {alias}.present IS NULL THEN 0 ELSE {alias}.{metric} END"


def _percentage(numerator: str, denominator: str, alias: str) -> str:
    """Calculate a percentage from same-scale measures and round its final value."""
    return f"{percentage(numerator, denominator)} AS {alias}"


def _population_cte(name: str, plan: Plan, as_of: date,
                    memberships: list[list[DimensionFilter]] | None = None) -> str:
    """Mark present groups so an absent group and missing exchange rate remain distinguishable."""
    sql = _basic_query(plan, as_of, raw=True, memberships=memberships)
    return f"{name} AS (SELECT result.*, 1 AS present FROM (\n{sql}\n) result)"


def _interval_index(start: date, grain: str, expression: str) -> str:
    """Align time buckets by their offset from the first bucket in each period."""
    return f"DATE_DIFF('{grain}', {_date(_floor(start, grain))}, {expression})"


def _bucket_count(start: date, end: date, grain: str) -> int:
    """Count the reporting buckets touched by an inclusive start and exclusive end."""
    first, last = _floor(start, grain), _floor(end - timedelta(days=1), grain)
    if grain in {"day", "week"}:
        return (last - first).days // (7 if grain == "week" else 1) + 1
    months = (last.year - first.year) * 12 + last.month - first.month
    return months // {"month": 1, "quarter": 3, "year": 12}[grain] + 1


def _period_comparison(plan: Plan, as_of: date) -> str:
    """Compare aligned reporting groups and return both levels, their difference and percentage change."""
    current_start, current_end = period_bounds(plan, as_of)
    prior_start, prior_end = baseline_bounds(plan, as_of)
    prior_plan = plan.model_copy(
        update={
            "period": "explicit",
            "start_date": prior_start.isoformat(),
            "end_date": (prior_end - timedelta(days=1)).isoformat(),
        }
    )
    ctes = [_population_cte("focus", plan, as_of), _population_cte("prior", prior_plan, as_of)]
    keys = _keys(plan.dimensions)
    grain = next((key for key in plan.dimensions if key in TIME_DIMENSIONS), None)
    predicates = _equal_keys([key for key in keys if key != grain], "focus", "prior")
    output = []
    side_limits = {}

    def observed(side: str, value: str) -> str:
        """Keep an empty group distinct from a time bucket outside the reporting window."""
        if side in side_limits:
            return f"CASE WHEN {side_limits[side]} THEN NULL ELSE {value} END"
        return value

    for key in keys:
        if key != grain:
            output.append(_display(key, f"COALESCE(focus.{key}, prior.{key})", plan.dimensions))
            continue
        focus_count = _bucket_count(current_start, current_end, grain)
        prior_count = _bucket_count(prior_start, prior_end, grain)
        current_offset = _interval_index(current_start, grain, f"focus.{grain}")
        prior_offset = _interval_index(prior_start, grain, f"prior.{grain}")
        if focus_count < prior_count:
            side_limits["focus"] = f"{prior_offset} >= {focus_count}"
        if prior_count < focus_count:
            side_limits["prior"] = f"{current_offset} >= {prior_count}"
        predicates.append(f"{current_offset} = {prior_offset}")
        current_bucket = f"CAST({_date(_floor(current_start, grain))} + {prior_offset} * INTERVAL '1 {grain}' AS DATE)"
        prior_bucket = f"CAST({_date(_floor(prior_start, grain))} + {current_offset} * INTERVAL '1 {grain}' AS DATE)"
        output.extend(
            [
                observed("focus", f"COALESCE(focus.{grain}, {current_bucket})") + f" AS {grain}",
                observed("prior", f"COALESCE(prior.{grain}, {prior_bucket})") + f" AS baseline_{grain}",
            ]
        )
    if "diagnosis" in plan.dimensions:
        output.append(
            "COALESCE(focus.diagnosis_description, prior.diagnosis_description) AS diagnosis_description"
        )
    for metric in plan.metrics:
        current = observed("focus", _absent_as_zero(metric, "focus"))
        previous = observed("prior", _absent_as_zero(metric, "prior"))
        delta = f"({current} - {previous})"
        output.extend(
            [
                _metric(metric, current, metric),
                _metric(metric, previous, f"baseline_{metric}"),
                _metric(metric, delta, f"change_{metric}"),
                _percentage(delta, previous, f"change_pct_{metric}"),
            ]
        )
    if set(plan.calculation_metrics) & MONEY_METRICS:
        output.extend(
            [
                observed("focus", "COALESCE(focus.missing_fx_claims, 0)") + " AS missing_fx_claims",
                observed("prior", "COALESCE(prior.missing_fx_claims, 0)") + " AS baseline_missing_fx_claims",
            ]
        )
    join = "FULL JOIN prior ON " + " AND ".join(predicates) if predicates else "CROSS JOIN prior"
    sort_keys = [*keys, f"baseline_{grain}"] if grain else keys
    order = "\nORDER BY " + ", ".join(sort_keys) if sort_keys else ""
    return "WITH " + ",\n".join(ctes) + "\nSELECT " + ", ".join(output) + f"\nFROM focus {join}{order}"


def _share(plan: Plan, as_of: date) -> str:
    """Calculate each numerator and denominator independently of any many-to-many breakdown."""
    numerator, memberships = plan.share_population()
    denominator = plan.model_copy(update={"dimensions": plan.share_within})
    ctes = [_population_cte("part", numerator, as_of, memberships), _population_cte("total", denominator, as_of)]
    keys, parent_keys = _keys(plan.dimensions), _keys(plan.share_within)
    output = []
    for key in keys:
        expression = f"total.{key}" if key in parent_keys else f"part.{key}"
        output.append(_display(key, expression, plan.dimensions))
    if "diagnosis" in plan.dimensions:
        side = "total" if "diagnosis" in plan.share_within else "part"
        output.append(f"{side}.diagnosis_description")
    for metric in plan.metrics:
        part = _absent_as_zero(metric, "part")
        output.extend(
            [
                _metric(metric, part, metric),
                _metric(metric, f"total.{metric}", f"denominator_{metric}"),
                _percentage(part, f"total.{metric}", f"share_pct_{metric}"),
            ]
        )
    if set(plan.calculation_metrics) & MONEY_METRICS:
        output.extend(
            [
                "COALESCE(part.missing_fx_claims, 0) AS missing_fx_claims",
                "total.missing_fx_claims AS denominator_missing_fx_claims",
            ]
        )
    predicates = " AND ".join(_equal_keys(parent_keys, "part", "total")) or "TRUE"
    if set(keys) == set(parent_keys):
        join = f"FROM total LEFT JOIN part ON {predicates}"
    else:
        join = f"FROM part JOIN total ON {predicates}"
    order = "\nORDER BY " + ", ".join(keys) if keys else ""
    return "WITH " + ",\n".join(ctes) + "\nSELECT " + ", ".join(output) + f"\n{join}{order}"


def _partitioned_rank(plan: Plan, as_of: date) -> str:
    """Rank each partition independently and measure exclusions before limiting the winners."""
    dimensions = set(plan.dimensions) | {item.dimension for item in plan.filters}
    countries = list(dict.fromkeys(code.upper() for code in plan.countries))
    if countries:
        dimensions.add("country")
    ctes, keys = _units(plan, as_of, dimensions, countries)
    parents = _keys(plan.rank_within)
    candidates = [key for key in plan.dimensions if key not in plan.rank_within]
    known = " AND ".join(f"{key} IS NOT NULL" for key in candidates)
    grouped, measures = _grouped(plan, keys, known)
    ctes.append(grouped)
    missing = "unmatched_claims" if plan.source == "claims" else "unmatched_entities"
    coverage = [f"COUNT(DISTINCT unit_id) FILTER (WHERE NOT ({known})) AS {missing}"]
    money = bool(set(plan.calculation_metrics) & MONEY_METRICS)
    if money:
        coverage.append(
            "COUNT(DISTINCT unit_id) FILTER (WHERE amount_sgd IS NULL) AS population_missing_fx_claims"
        )
    ctes.append(
        "partitions AS (SELECT "
        + ", ".join([*parents, *coverage])
        + " FROM units GROUP BY "
        + ", ".join(parents)
        + ")"
    )
    output = [
        _display(key, f"p.{key}" if key in parents else f"g.{key}", plan.rank_within) for key in keys
    ]
    predicates = _equal_keys(parents, "p", "g")
    predicates.append(f"g.{plan.sorting_measure} IS NOT NULL")
    join = "FROM partitions p LEFT JOIN grouped g ON " + " AND ".join(predicates)
    if "diagnosis" in plan.dimensions:
        join += (
            " LEFT JOIN (SELECT NULLIF(TRIM(icd_code), '') AS code, MIN(NULLIF(TRIM(descr), '')) AS label "
            "FROM ref_icd GROUP BY 1) icd_labels ON icd_labels.code = "
            + ("p.diagnosis" if "diagnosis" in parents else "g.diagnosis")
        )
        output.append("icd_labels.label AS diagnosis_description")
    direction = "DESC" if plan.rank == "top" else "ASC"
    sort_keys = [
        f"g.{plan.sorting_measure} {direction} NULLS LAST",
        *(f"g.{key}" for key in keys if key not in parents),
    ]
    window = (
        "PARTITION BY " + ", ".join(f"p.{key}" for key in parents) + " ORDER BY " + ", ".join(sort_keys)
    )
    output.append(
        f"CASE WHEN g.{plan.sorting_measure} IS NOT NULL THEN ROW_NUMBER() OVER ({window}) END AS rank_position"
    )
    output.extend(_metric(metric, f"g.{metric}", metric) for metric in measures)
    output.append(f"p.{missing}")
    if money:
        output.append("p.population_missing_fx_claims")
    return (
        "WITH "
        + ",\n".join(ctes)
        + "\nSELECT "
        + ", ".join(output)
        + "\n"
        + join
        + f"\nQUALIFY rank_position IS NULL OR rank_position <= {plan.limit}"
        + "\nORDER BY "
        + ", ".join([*parents, "rank_position"])
    )


def compile_analysis(plan: Plan, as_of: date) -> str:
    """Compile one advanced operation over a validated set of business measures."""
    if plan.comparison != "none":
        return _period_comparison(plan, as_of)
    if plan.share:
        return _share(plan, as_of)
    return _partitioned_rank(plan, as_of)
