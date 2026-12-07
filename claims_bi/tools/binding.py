"""Bind typed registry terms while preserving every accepted analytical role."""

from dataclasses import dataclass

from ..sql.analytics import IDENTITY, LOOKUPS, _literal
from ..domain.countries import COUNTRY_ALIASES
from ..sql.database import execute
from ..agent.plan import DimensionFilter, Plan
from ..telemetry.tracing import span

REGISTRIES = {
    "provider": ("provider", "provider_id", "name"),
    "doctor": ("doctor", "doctor_id", "name"),
    "drug": ("drug", "drug_id", "name"),
    "diagnosis": ("ref_icd", "icd_code", "descr"),
    "country": ("provider", "country_code", "country_code"),
}
ROLES = {"population": "filters", "numerator": "numerator_filters"}


class AmbiguousIdentity(ValueError):
    """A singular reference matches several distinct entries in the declared registry."""


@dataclass(frozen=True)
class Resolution:
    """Record canonical alternatives authorized by registry results for one filter."""

    role: str
    index: int
    terms: tuple[str, ...]
    values: tuple[str, ...]


def registry_query(dimension: str, term: str, collective: bool) -> str:
    """Match names or codes within a single catalog dimension, including padded lookup codes."""
    restriction = ""
    if dimension in LOOKUPS:
        _, category, _, numeric = LOOKUPS[dimension]
        table, key, label = "lookup", "value", "descr"
        restriction = f"type = {_literal(category)} AND "
    else:
        table, key, label = REGISTRIES[dimension]
        numeric = dimension in IDENTITY
    if dimension == "country":
        term = COUNTRY_ALIASES.get(term.casefold(), term)
    explicit_id = dimension in IDENTITY and term.startswith("@id/")
    if explicit_id:
        term = term.removeprefix("@id/")
    value = _literal(term)
    canonical = f"TRIM(CAST({key} AS VARCHAR))"
    matches = [f"LOWER({canonical}) = LOWER({value})"]
    if not explicit_id:
        matches.append(f"LOWER(TRIM({label})) = LOWER({value})")
    if numeric:
        canonical = f"COALESCE(CAST(TRY_CAST({key} AS BIGINT) AS VARCHAR), {canonical})"
        matches.append(f"TRY_CAST({key} AS BIGINT) = TRY_CAST({value} AS BIGINT)")
    elif dimension == "country":
        canonical = f"UPPER({canonical})"
    limit = "" if collective else " LIMIT 2"
    return (
        f"SELECT {canonical} AS entity_key, MIN(TRIM({label})) AS display_label "
        f"FROM {table} WHERE {restriction}({' OR '.join(matches)}) GROUP BY 1 ORDER BY 1{limit}"
    )


def verify_binding(accepted: Plan, bound: Plan, receipts: list[Resolution]) -> None:
    """Reject every change except a documented value substitution in the same filter slot."""
    expected = accepted.model_dump()
    for receipt in receipts:
        item = expected[ROLES[receipt.role]][receipt.index]
        if tuple(item["values"]) != receipt.terms:
            raise ValueError("The entity receipt belongs to a different condition.")
        item.update(values=list(receipt.values), no_matches=not receipt.values)
    if expected != bound.model_dump():
        raise ValueError("Entity resolution changed an accepted business role.")


def resolve_rows(dimension, term, collective, run, cache):
    """Record one read-only lookup and cache its rows for this request alone."""
    key = (dimension, term.casefold(), collective)
    if key not in cache:
        sql = registry_query(dimension, term, collective)
        run.path.append("resolve " + dimension)
        with span("tool.resolve_entity"):
            result = execute(sql)
        run.record_query(result, sql)
        if not result["ok"]:
            raise RuntimeError(result["error"])
        cache[key] = result["rows"]
    return cache[key]


def bind(accepted: Plan, identity_modes: dict, run, resolved=None, absent=None) -> Plan:
    """Resolve exactly the submitted filters and keep lookup SQL in execution order."""
    accepted.validate_query()
    receipts = []
    fields = {}
    cache = {}
    resolved = {} if resolved is None else resolved
    for role, field in ROLES.items():
        conditions = []
        for index, item in enumerate(getattr(accepted, field)):
            dimension = item.dimension
            collective = identity_modes.get((role, index)) == "all_matching"
            keys = []
            for term in item.values:
                term = term.strip()
                cache_key = (dimension, term.casefold(), collective)
                if cache_key not in cache:
                    if term.casefold() == "unknown":
                        values = ["Unknown"]
                    elif dimension == "currency":
                        values = [term.upper()]
                    elif dimension == "status":
                        values = [term.casefold()]
                    else:
                        rows = resolve_rows(dimension, term, collective, run, resolved)
                        if not rows and absent is not None:
                            absent.append((dimension, term))
                        if len(rows) > 1 and not collective:
                            raise AmbiguousIdentity(
                                f"Which {dimension.replace('_', ' ')} do you mean? "
                                "The name matches multiple registry entries. Give an ID or ask for all matches."
                            )
                        values = []
                        for key, display in rows:
                            identifier = ("@id/" if dimension in IDENTITY else "") + str(key)
                            values.append(identifier)
                            if display:
                                run.display_labels[(dimension, identifier)] = display
                    cache[cache_key] = values
                keys.extend(cache[cache_key])
            values = list(dict.fromkeys(keys))
            receipts.append(Resolution(role, index, tuple(item.values), tuple(values)))
            conditions.append(
                DimensionFilter(
                    dimension=dimension, values=values, exclude=item.exclude, no_matches=not values
                )
            )
        fields[field] = conditions
    result = accepted.model_copy(update=fields)
    verify_binding(accepted, result, receipts)
    result.validate_query()
    return result
