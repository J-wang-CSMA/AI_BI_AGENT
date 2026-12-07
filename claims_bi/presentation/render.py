"""Turn returned rows into business answers without another model call."""

from dataclasses import dataclass
from datetime import date, timedelta
from numbers import Real

from ..agent.plan import TIME_DIMENSIONS, Plan

LABELS = {
    "claim_count": "Claims", "visit_count": "Visits", "entity_count": "Count",
    "total_amount_sgd": "Claim amount (SGD)", "average_amount_sgd": "Average claim size (SGD)",
    "missing_fx_claims": "Claims without a usable SGD amount",
    "unmatched_claims": "Claims without a matching category",
    "provider_type": "Provider type", "visit_type": "Visit type", "drug_type": "Drug type",
    "rank_position": "Rank within group", "population_missing_fx_claims": "Population without a usable SGD amount",
    "unmatched_entities": "Entities without a matching category",
}


def label(column: str) -> str:
    """Return a readable heading while preserving familiar measure units."""
    for prefix, heading in (
        ("change_pct_", "Change in {} (%)"), ("share_pct_", "Share of {} (%)"),
        ("baseline_", "Baseline {}"), ("change_", "Change in {}"), ("denominator_", "Denominator {}"),
    ):
        if column.startswith(prefix):
            subject = label(column.removeprefix(prefix))
            if prefix in {"change_pct_", "share_pct_"}:
                subject = subject.replace(" (SGD)", "")
            return heading.format(subject[:1].lower() + subject[1:])
    return LABELS.get(column, column.replace("_", " ").capitalize())


def format_value(column: str, value) -> str:
    """Keep missing values distinct from zero and round currency only for display."""
    if value is None:
        return "Unavailable"
    if isinstance(value, int) and not isinstance(value, bool):
        suffix = ".00%" if "_pct_" in column else ".00" if "sgd" in column.lower() else ""
        return f"{value:,d}{suffix}"
    if isinstance(value, Real) and not isinstance(value, bool):
        if "_pct_" in column:
            return f"{value:,.2f}%"
        if "sgd" in column.lower() or isinstance(value, float) and not value.is_integer():
            return f"{value:,.2f}"
        return f"{value:,.0f}"
    return str(value).replace("\n", " ")


def table(columns: list[str], rows: list[list]) -> str:
    """Format an entire result, including its labels, as a Markdown table."""
    header = "| " + " | ".join(map(label, columns)) + " |"
    rule = "| " + " | ".join("---" for _ in columns) + " |"
    body = ["| " + " | ".join(format_value(c, v).replace("|", "\\|") for c, v in zip(columns, row)) + " |"
            for row in rows]
    return "\n".join([header, rule, *body])


def describe(plan: Plan, as_of: date, display_labels=None) -> str:
    """State the population, time window and business meaning behind a result."""
    from ..sql.analytics import baseline_bounds, period_bounds

    start, end = period_bounds(plan, as_of)
    if start is not None:
        span = f" from {start.isoformat()} to {(end - timedelta(days=1)).isoformat()}"
    else:
        span = f" through {as_of.isoformat()}"
    if plan.source != "claims":
        text = f"The {plan.source} registry includes entities with no recorded claim."
    elif plan.date_basis.endswith("_event"):
        event = {"approval_event": "approval", "rejection_event": "rejection",
                 "void_event": "voiding"}[plan.date_basis]
        text = f"Each distinct claim with a recorded {event}{span} is counted once per reporting group."
        if plan.status == "all":
            text += " A later reversal does not remove a recorded event."
        else:
            text += f" Only claims with current status {plan.status} as of {as_of.isoformat()} are included."
    elif plan.status == "approved" and plan.date_basis == "approval":
        text = f"Claims approved as of {as_of.isoformat()} are grouped or counted by approval date{span}."
    else:
        basis = {"visit": "visit", "approval": "approval", "rejection": "rejection",
                 "void": "voiding"}[plan.date_basis]
        scope = "all statuses" if plan.status == "all" else f"{plan.status} status"
        text = f"Figures cover {scope} by {basis} date{span}."
    if any("amount_sgd" in m for m in plan.metrics):
        text += " Amounts use the submitted claim amount in SGD."
    if "visit_count" in plan.metrics:
        text += " Each distinct claim counts as one visit."
    scopes = []
    if plan.countries:
        scopes.append("provider country in " + ", ".join(display_value("country", code, display_labels) for code in plan.countries))
    scopes.extend(_filter_scope(item, display_labels) for item in plan.filters)
    if scopes:
        text += " The population is limited by " + " and ".join(scopes) + "."
    if plan.whole_claim_links and set(plan.dimensions) & {"drug", "drug_type", "diagnosis"}:
        text += " Qualifying claims contribute once to each of their attached reporting categories."
    if plan.source == "claims" and any(item.exclude and item.dimension in {"diagnosis", "drug", "drug_type"}
                                       for item in [*plan.filters, *plan.numerator_filters]):
        text += " An excluded diagnosis or drug removes the whole claim from the population to which that filter applies."
    if plan.comparison != "none":
        prior_start, prior_end = baseline_bounds(plan, as_of)
        text += (
            f" The baseline covers {prior_start.isoformat()} to {(prior_end - timedelta(days=1)).isoformat()}. "
            "Change equals the current value minus the baseline. Percentage change uses the baseline as its denominator."
        )
        if set(plan.dimensions) & TIME_DIMENSIONS:
            text += " Reporting buckets are paired in order from the start of each window. An unpaired bucket has no comparable change."
    if plan.share:
        scope = ", ".join(label(dim).lower() for dim in plan.share_within)
        grouping = f" within each {scope} group" if scope else " across the whole population"
        text += f" The denominator is the eligible {plan.source} population{grouping}, under the same base filters."
        if plan.numerator_filters:
            text += " The numerator also requires " + " and ".join(_filter_scope(item, display_labels) for item in plan.numerator_filters) + "."
        if set(plan.dimensions) & {"diagnosis", "drug", "drug_type"}:
            text += " A claim can belong to multiple categories, so their shares can total more than 100%."
    if plan.rank != "none":
        grouping = ", ".join(label(dim).lower() for dim in plan.rank_within)
        within = f" within each {grouping} group" if grouping else ""
        order = "highest" if plan.rank == "top" else "lowest"
        text += f" Ranking uses the {order} {label(plan.sorting_measure).lower()}{within}. Equal scores use ascending category keys."
    return text


def display_value(dimension, value, labels=None) -> str:
    """Preserve the actual key and add a recognizable label when the registry resolved one."""
    if value is None:
        return "Unavailable"
    raw = str(value)
    name = (labels or {}).get((dimension, raw))
    if dimension == "country" and (not name or str(name).casefold() == raw.casefold()):
        from ..domain.countries import COUNTRY_CODES

        name = next((country.title() for country, code in COUNTRY_CODES.items() if code == raw.upper()), None)
    if name and str(name).casefold() != raw.casefold():
        key = "ID " + raw.removeprefix("@id/") if raw.startswith("@id/") else raw
        return f"{name} ({key})"
    return "ID " + raw.removeprefix("@id/") if raw.startswith("@id/") else raw


def _filter_scope(item, display_labels=None) -> str:
    """Describe an inclusion or exclusion using the grounded registry values."""
    relation = "outside" if item.exclude else "in"
    return f"{label(item.dimension).lower()} {relation} " + ", ".join(
        display_value(item.dimension, value, display_labels) for value in item.values
    )


@dataclass
class Report:
    """Keep the displayed cells, their interpretation and coverage together across formats."""

    columns: list[str]
    rows: list[list]
    context: str
    notes: list[str]
    summary: str
    scalar: bool = False

    def text(self, view: str = "auto") -> str:
        """Render all figures without changing or recalculating the source table."""
        if not self.rows:
            body = self.summary
        elif view == "table" or (view in {"auto", "number"} and not self.scalar):
            body = table(self.columns, self.rows)
        elif view == "text" and not self.scalar:
            body = "\n".join(
                ", ".join(f"{label(key)} {format_value(key, value)}" for key, value in zip(self.columns, row)) + "."
                for row in self.rows
            )
        else:
            body = self.summary
        return body + "\n\n" + " ".join([self.context, *self.notes])


def build_report(plan: Plan, result: dict, as_of: date, display_labels=None) -> Report:
    """Prepare a complete typed result, including coverage of partitions with no eligible winner."""
    columns, rows = result["columns"], result["rows"]
    context = describe(plan, as_of, display_labels)
    if not rows:
        return Report([], [], context, [], "No matching records were found.")

    hidden = set()
    notes = []
    if plan.rank_within:
        notes.append("Ranking coverage counts apply to each partition before limiting its winners.")
        position = columns.index("rank_position")
        for row in rows:
            if row[position] is None:
                group = ", ".join(f"{label(dim)} {display_value(dim, row[columns.index(dim)], display_labels)}"
                                  for dim in plan.rank_within)
                affected = "unmatched_claims" if "unmatched_claims" in columns else "unmatched_entities"
                missing = row[columns.index(affected)]
                notes.append(f"{group} has no rankable category. {missing:,} had no matching category.")
                if "population_missing_fx_claims" in columns:
                    fx = row[columns.index("population_missing_fx_claims")]
                    noun = "claim" if fx == 1 else "claims"
                    notes.append(f"{fx:,} {noun} in that group had no usable SGD amount.")
        rows = [row for row in rows if row[position] is not None]
        if not rows:
            return Report([], [], context, notes, "No matching categories could be ranked.")
        for key in ("population_missing_fx_claims", "unmatched_claims", "unmatched_entities"):
            if key in columns and not any(row[columns.index(key)] for row in rows):
                hidden.add(key)
    if "population_missing_fx_claims" in columns and not plan.rank_within:
        excluded = rows[0][columns.index("population_missing_fx_claims")]
        if excluded:
            noun = "claim" if excluded == 1 else "claims"
            notes.append(f"{excluded:,} {noun} in the ranking population had no usable SGD amount.")
        hidden.add("population_missing_fx_claims")
    unmatched_column = next((key for key in ("unmatched_claims", "unmatched_entities") if key in columns), None)
    if unmatched_column and not plan.rank_within:
        unmatched = rows[0][columns.index(unmatched_column)]
        unit = "claims" if unmatched_column == "unmatched_claims" else "entities"
        notes.append(f"{unmatched:,} {unit} had no matching category in this ranking.")
        hidden.add(unmatched_column)
        if all(rows[0][columns.index(d)] is None for d in plan.dimensions):
            return Report([], [], context, notes, "No matching categories could be ranked.")
    if "missing_fx_claims" in columns:
        missing = [row[columns.index("missing_fx_claims")] for row in rows]
        if len(missing) == 1 or not any(missing):
            hidden.add("missing_fx_claims")
            if any(missing):
                subject = "claim was" if missing[0] == 1 else "claims were"
                notes.append(f"{missing[0]:,} {subject} excluded from the SGD calculation.")
        else:
            notes.append("The coverage column counts claims excluded from each SGD calculation.")
    for key in ("baseline_missing_fx_claims", "denominator_missing_fx_claims"):
        if key in columns and not any(row[columns.index(key)] for row in rows):
            hidden.add(key)
    percent_columns = [i for i, column in enumerate(columns) if "_pct_" in column]
    if any(row[index] is None for row in rows for index in percent_columns):
        notes.append("A percentage is unavailable when its denominator is zero or either required amount is missing.")

    indices = [i for i, c in enumerate(columns) if c not in hidden]
    shown = [columns[i] for i in indices]
    values = [
        [display_value(columns[i], row[i], display_labels)
         if row[i] is not None and columns[i] in plan.dimensions else row[i] for i in indices]
        for row in rows
    ]
    scalar = len(shown) == len(rows) == 1 and not plan.dimensions and shown[0] in plan.metrics
    body = ""
    if scalar:
        column = shown[0]
        unit = plan.source if column == "entity_count" else label(column).lower()
        value = format_value(column, values[0][0])
        if column in {"entity_count", "claim_count", "visit_count"}:
            body = f"The count is {value} {unit}."
        else:
            body = f"The {unit} is {value}."
    return Report(shown, values, context, notes, body, scalar)


def render(plan: Plan, result: dict, as_of: date) -> str:
    """Render the default answer for the CLI and independent evaluation tools."""
    return build_report(plan, result, as_of).text()
