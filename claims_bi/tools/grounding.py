"""Ground original question spans in the public reference tables before deciding their roles."""

import re

from ..sql.analytics import LOOKUPS, _literal
from ..domain.countries import COUNTRY_ALIASES, COUNTRY_CODES
from ..sql.database import execute
from ..telemetry.tracing import span
from .binding import REGISTRIES, resolve_rows
from ..domain.catalog import REPORT_UNIT_NAMES


def _words(value: str) -> tuple[str, ...]:
    """Compare whole words and identifiers without classifying a question."""
    return tuple(re.findall(r"[^\W_]+", value.casefold()))


def _quoted(value: str, citation: str, dimension: str) -> bool:
    """Check that a selection or its cataloged country alias occurs as whole words in its citation."""
    candidates = [value.removeprefix("@id/")]
    if dimension == "country":
        candidates += [name for name, code in COUNTRY_ALIASES.items() if code == value.upper()]
    haystack = _words(citation)
    for candidate in candidates:
        needle = _words(candidate)
        if needle and any(haystack[i : i + len(needle)] == needle for i in range(len(haystack))):
            return True
    return False


def _labels_sql() -> str:
    """Only labels and ICD codes from public reference tables can become candidate mentions."""
    axes = " ".join(
        f"WHEN {_literal(kind)} THEN {_literal(dim)}" for dim, (_, kind, _, _) in LOOKUPS.items()
    )
    parts = [f"SELECT CASE type {axes} END AS axis, descr AS label FROM lookup"]
    for dim, (table, _, label) in REGISTRIES.items():
        if dim != "country":
            parts.append(f"SELECT {_literal(dim)}, {label} FROM {table}")
    parts.append("SELECT 'diagnosis', icd_code FROM ref_icd")
    return " UNION ALL ".join(parts)


def mention_query(question: str) -> str:
    """Ask for possible literal matches. Full-word boundaries are verified locally."""
    return (
        f"WITH labels AS ({_labels_sql()}) SELECT DISTINCT axis, TRIM(label) AS label "
        f"FROM labels WHERE axis IS NOT NULL AND LENGTH(TRIM(label)) >= 2 "
        f"AND LOWER({_literal(question)}) LIKE '%' || LOWER(TRIM(label)) || '%' ORDER BY 1, 2"
    )


def _only_reporting_unit(term, question, record):
    """Recognize country text entirely inside a declared monetary unit, retaining separate country mentions."""
    measures = [*getattr(record, "measures", ()), *getattr(record, "display", ())]
    if order := getattr(record, "order_by", None):
        measures.append(order)
    if not any(m.metric.endswith("_sgd") for m in measures):
        return False
    if not any(_quoted(term, label, "") for label in REPORT_UNIT_NAMES):
        return False
    residual = question
    for label in sorted(REPORT_UNIT_NAMES, key=len, reverse=True):
        residual = re.sub(r"(?<!\w)" + re.escape(label) + r"(?!\w)", " ", residual, flags=re.IGNORECASE)
    return not _quoted(term, residual, "")


class GroundingSession:
    """Keep public lookup receipts local and expose only actual source spans and their matching axes."""

    def __init__(self, run):
        """Set up receipt and reference caches private to one admitted question."""
        self.run = run
        self.resolved = {}
        self.source = None
        self.matches = {}
        self.reconsidered = False

    def mentions(self, question: str) -> dict[str, tuple[str, ...]]:
        """Match labels independently of the submitted filters, including unquoted lower-case names."""
        if self.source == question:
            return self.matches
        sql = mention_query(question)
        self.run.path.append("locate named references")
        with span("tool.check_reference"):
            result = execute(sql)
        self.run.record_query(result, sql)
        if not result["ok"]:
            raise RuntimeError(result["error"])
        locations = {}

        def add(axis, value, flags=re.IGNORECASE):
            pattern = r"(?<!\w)" + re.escape(value) + r"(?!\w)"
            for match in re.finditer(pattern, question, flags):
                locations.setdefault(match.span(), set()).add(axis)

        for axis, value in result["rows"]:
            add(axis, value)
        for alias in COUNTRY_ALIASES:
            add("country", alias)
        for code in set(COUNTRY_CODES.values()):
            add("country", code, flags=0)
        spans = sorted(locations, key=lambda p: (p[0], -p[1]))
        matches = {}
        for start, end in spans:
            if any(
                left <= start and end <= right and (left, right) != (start, end) for left, right in spans
            ):
                continue
            surface = question[start:end]
            matches.setdefault(surface, set()).update(locations[start, end])
        self.source = question
        self.matches = {name: tuple(sorted(axes)) for name, axes in matches.items()}
        return self.matches

    def review(self, record, question: str):
        """Check proposed selections and independently account for named values absent from the draft."""
        from ..agent.intent import IntentIssue

        population = getattr(record, "population", None)
        sets = [(("population", "filters"), population.filters)] if population else []
        if not population and hasattr(record, "filters"):
            sets.append((("filters",), record.filters))
        if hasattr(record, "numerator_filters"):
            sets.append((("numerator_filters",), record.numerator_filters))
        terminal = hasattr(record, "focus")
        if population and population.valuation and population.valuation.basis != "latest_submitted":
            return []
        if not sets and (not terminal or record.focus not in {"entity", "population"}):
            return []
        original = self.mentions(question)
        conditions = [f for _, entries in sets for f in entries]
        issues = []
        drug_axes = {axis for axes_for_term in original.values() for axis in axes_for_term} & {
            "drug",
            "drug_type",
        }
        if population:
            positive_links = [
                f for f in population.filters if f.dimension in {"drug", "drug_type"} and not f.exclude
            ]
            if len(positive_links) >= 2 and not (population.links and population.links.relationship):
                issues.append(
                    IntentIssue(
                        "linked_subject",
                        "Identify whether the selected product must satisfy the second criterion itself, or both conditions attach to the claim. "
                        "Use independent_by_default when the question states no row relationship. Retain its requested display scope.",
                        ("population", "links"),
                    )
                )
        for term, axes in original.items():
            if axes == ("country",) and _only_reporting_unit(term, question, record):
                continue
            assigned = [f for f in conditions if any(_quoted(v, term, f.dimension) for v in f.values)]
            if assigned:
                continue
            contextual = any(
                _words(context.value) == _words(term)
                and _quoted(term, context.quote, "")
                and (terminal or context.use != "definition_needed")
                and context.cue
                and _quoted(context.cue, context.quote, "")
                and not _quoted(context.cue, term, "")
                for context in record.reference_context
            )
            if contextual:
                continue
            if terminal:
                if record.focus in {"entity", "population"}:
                    issues.append(
                        IntentIssue(
                            "reconsider_operation",
                            f"The question already names {term!r} in {', '.join(axes)}. "
                            "Use the supplied reference if it resolves the choice. Otherwise clarify the separate "
                            "missing input and account for this existing reference in reference_context.",
                            ("operation",),
                        )
                    )
                continue
            extra = (
                [("population", "links")]
                if population and len(drug_axes) == 2 and drug_axes.intersection(axes)
                else []
            )
            issues.append(
                IntentIssue(
                    "unassigned_reference",
                    f"The question mentions {term!r} in {', '.join(axes)}. Include its requested selection "
                    "or identify the distinct words establishing its non-selection use. Preserve all other conditions.",
                    *(p for p, _ in sets),
                    ("reference_context",),
                    *extra,
                )
            )
        for path, items in sets:
            for idx, condition in enumerate(items):
                if condition.quote not in question:
                    continue
                for value in condition.values:
                    if not _quoted(value, condition.quote, condition.dimension):
                        if condition.dimension not in {"status", "currency"}:
                            issues.append(
                                IntentIssue(
                                    "selection_source",
                                    "Copy the named registry value or its stated identifier from the selection citation.",
                                    (*path, idx, "values"),
                                    (*path, idx, "quote"),
                                )
                            )
                        continue
                    if condition.dimension not in {*REGISTRIES, *LOOKUPS} or value.casefold() == "unknown":
                        continue
                    alternatives = {
                        axis
                        for term, axes in original.items()
                        if _words(value) == _words(term)
                        for axis in axes
                    }
                    if alternatives and condition.dimension not in alternatives:
                        collective = condition.identity == "all_matching"
                        if not resolve_rows(
                            condition.dimension, value, collective, self.run, self.resolved
                        ):
                            names = ", ".join(sorted(alternatives))
                            issues.append(
                                IntentIssue(
                                    "reference_domain",
                                    f"The named value matches {names}. Set its reference dimension while retaining the role, polarity and value.",
                                    (*path, idx, "dimension"),
                                )
                            )
        return issues
