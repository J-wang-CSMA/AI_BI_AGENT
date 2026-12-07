"""Immutable business decisions and their deterministic translation to the SQL compiler."""

from calendar import monthrange
from datetime import date, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..config import result_limit

from .plan import (
    REGISTRY_DIMENSIONS,
    TIME_DIMENSIONS,
    Dimension,
    DimensionFilter,
    Metric,
    Plan,
)
from ..tools.calendar_evidence import check_named, check_relative, written_dates
from ..domain.catalog import CATALOG_VERSION, CLOCKS, GAPS, RESTRICTIONS

View = Literal["auto", "text", "number", "table", "chart", "dashboard"]
Multiplicity = Literal["single", "all_matching"]
Grain = Literal["day", "week", "month", "quarter", "year"]
Attribute = Literal[
    "country",
    "provider",
    "provider_type",
    "region",
    "diagnosis",
    "specialty",
    "visit_type",
    "status",
    "drug",
    "drug_type",
    "doctor",
    "currency",
]
State = Literal["approved", "rejected", "voided", "pending"]
RolePath = tuple[str | int, ...]


class IntentIssue(ValueError):
    """Identify one rejected semantic role and the precise paths a repair may edit."""

    def __init__(self, code: str, message: str, *paths: RolePath):
        """Attach a stable cause and exact writable role paths to the validation finding."""
        super().__init__(message)
        self.code = code
        self.paths = paths


class Record(BaseModel):
    """Reject unrecognized fields and prevent changes to an accepted business role."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class Cited(Record):
    """Attach an exact span of the original question to an explicitly selected role."""

    quote: str


class Measure(Cited):
    """Name one requested measure with its unit."""

    metric: Metric


class Group(Cited):
    """Name one dimension of the displayed result or denominator."""

    dimension: Dimension
    row_cue: str | None = Field(
        default=None,
        description="Only for chronological output. If separate calendar rows are requested, cite the row instruction. Null is enough for a stated output cadence such as weekly. A date field and interval alone select records.",
    )


class Selection(Cited):
    """Select alternatives within one typed dimension, with one identity policy per condition."""

    dimension: Attribute = Field(
        description="Choose the source of the value: visit_type classifies a visit; diagnosis is an ICD code/description; drug is an individual product; drug_type classifies a product. A group label is not automatically a population filter."
    )
    values: tuple[str, ...]
    exclude: bool
    identity: Multiplicity

    def predicate(self) -> DimensionFilter:
        """Translate the already interpreted business condition without resolving its entity IDs."""
        return DimensionFilter(dimension=self.dimension, values=list(self.values), exclude=self.exclude)


class CurrentState(Cited):
    """Restrict the latest visible claim decision to this state."""

    quote: str = Field(
        description="Copy the description of the claims whose state qualifies them, including its noun or current-time qualifier when present. An insurer acting is a different role."
    )
    state: State
    qualification: Literal["claim_property", "state_at_cutoff"] | None = Field(
        default=None,
        description="Explain why this is a current membership condition. Use claim_property for a description modifying which claims qualify, or state_at_cutoff for an independently required latest status.",
    )
    membership_anchor: str | None = Field(
        default=None,
        description="Normally null. If the clause uses a paraphrase of the canonical state label, cite the record noun or time qualifier establishing a current-state condition.",
    )
    state_expression: str | None = Field(
        default=None,
        description="Exact status modifier within quote. For claim_property this modifier attaches directly to its noun. An action that a separate actor performed is not a noun modifier.",
    )


class Clock(Cited):
    """Choose exactly one reporting date independently of population status and calendar window."""

    source: Literal[
        "visit_date",
        "effective_approval",
        "effective_rejection",
        "effective_void",
        "recorded_approval",
        "recorded_rejection",
        "recorded_void",
    ] = Field(description=" ".join(f"{name}: {meaning}" for name, (_, meaning) in CLOCKS.items()))
    quote: str = Field(
        description="For recorded activity copy the action as an occurrence, including its actor, event noun or historical qualification. A status adjective on the counted records is current membership; omit the clock for its catalog default. For an explicitly named date field cite just the field or date clause."
    )
    occurrence: Literal["visit", "action_taken", "effective_decision_date"] | None = Field(
        default=None,
        description="Identify what happened at the reported time: a visit, a decision action someone took, or the effective decision on the latest claim version. A later reversal only preserves an action taken.",
    )


class RelativeWindow(Cited):
    """Locate a reporting window from calendar units relative to the supplied date."""

    kind: Literal["completed", "to_date"]
    unit: Grain
    count: int


class RollingDays(Cited):
    """A stated number of consecutive days through the supplied reporting cutoff."""

    trailing_days: int


class NamedPeriod(Cited):
    """One calendar year, month or quarter identified independently of the reference date."""

    year: int = Field(
        description="Calendar year explicitly identified in the quoted question. Never infer this field from the supplied as_of. A count of calendar units uses RelativeWindow."
    )
    month: int | None
    quarter: int | None


class DateWindow(Cited):
    """Name the inclusive boundaries of a particular reporting interval."""

    start: str
    end: str
    bounds: Literal["inclusive", "exclude_start", "exclude_end", "exclude_both"] = Field(
        default="inclusive",
        description="Enter the named endpoints as written, then identify any excluded endpoints. Python adjusts them once.",
    )


class LinkRoles(Cited):
    """Separate claim membership, displayed links and numerator membership."""

    eligibility: Literal["same_link", "same_claim"]
    display: Literal["matching_only", "all_attached", "evidence_bearing"] = Field(
        description="All attached labels, only links satisfying every display condition, or each link supporting any of the conditions. This choice is independent of how the claim qualifies."
    )
    numerator: Literal["same_link", "same_claim"]
    relationship: (
        Literal["one_qualifying_product", "products_may_differ", "independent_by_default"] | None
    ) = Field(
        default=None,
        description="What must satisfy the linked predicates? Choose one_qualifying_product if the selected medication itself must have the class; products_may_differ if independent medications may qualify the same claim; independent_by_default for a conjunction with no explicit row relationship. Null when there is only one linked predicate. Cite the relevant clause in quote.",
    )
    relationship_quote: str | None = Field(
        default=None,
        description="For a relationship explicitly stated by the analyst, copy the clause describing which product or products establish the conditions. Otherwise null.",
    )


class Valuation(Cited):
    """Identify the basis of a monetary request independent of its output units."""

    basis: Literal["latest_submitted", "at_decision", "paid", "itemized"]


class Population(Record):
    """Identify the common set of eligible claims before any numerator restriction."""

    current_state: CurrentState | None = Field(
        description="Only a qualification on the latest snapshot. A decision action by an actor does not imply a state at cutoff. Use null unless the resulting state independently qualifies the claims."
    )
    clock: Clock | None = Field(
        description="Null applies the catalog default. If the analyst specifies a date basis, select that source even when a different current-state filter or primary measure also appears."
    )
    window: RelativeWindow | RollingDays | NamedPeriod | DateWindow | None = Field(
        description="Null for omitted time scope (all history through as_of). A written calendar year/month/quarter uses year and optional month/quarter even if it equals the last completed period. Use a relative window only when the question locates it relative to the cutoff."
    )
    filters: tuple[Selection, ...] = Field(
        description="Eligibility for the entire report. For a share this defines the universe before calculating either the part or its denominator. Preserve restrictions on the data under review even when the numerator is described separately."
    )
    links: LinkRoles | None
    valuation: Valuation | None


class ReferenceContext(Cited):
    """Explain an observed registry mention which intentionally does not restrict the calculation."""

    value: str
    use: Literal["example", "display_only", "unselected_option", "measurement_unit", "definition_needed"]
    cue: str | None = Field(
        default=None,
        description="Words in the cited clause identifying an illustration, unit, display label or excluded option. The registry name alone cannot explain its role.",
    )


class Request(Record):
    """Keep the requested presentation independent of all analytical roles."""

    presentation: View = Field(
        description="Auto unless the analyst explicitly requests a view. An interrogative, a ranking or several rows is not a request for a view."
    )
    presentation_quote: str | None
    reference_context: tuple[ReferenceContext, ...] = Field(
        default=(),
        description="Normally empty. Only list a named registry value here if it is explicitly illustrative, displayed, an unselected alternative, or needs an analyst's definition. Cite the clause establishing that use.",
    )


class Aggregate(Request):
    """Return the requested measures at the ordered grain."""

    population: Population
    measures: tuple[Measure, ...]
    groups: tuple[Group, ...] = Field(
        description="One row per explicitly requested key in order. Use [] for a single total. A calendar group citation must name the repeated output unit or expressly ask for separate dates. The reporting field and interval only determine eligibility."
    )


class Ranking(Request):
    """Rank an entity by one measure and show independently selected measures."""

    population: Population
    entity: Group
    within: tuple[Group, ...]
    order_by: Measure
    display: tuple[Measure, ...]
    direction: Literal["top", "bottom"]
    places: int
    rank_quote: str


class Share(Aggregate):
    """Calculate part and whole at their independently declared grains."""

    denominator_by: tuple[Group, ...] = Field(
        description="Group keys at which the whole restarts. A global denominator has no keys."
    )
    numerator_filters: tuple[Selection, ...] = Field(
        description="Only the properties distinguishing the requested part from the otherwise eligible whole. Cite the part or target clause identifying the subset. A precondition applying to every eligible claim belongs in population.filters and limits both sides."
    )


class RelativeBaseline(Cited):
    """Compare to the preceding matching period or the matching interval one year earlier."""

    kind: Literal["previous_period", "previous_year"]


class Change(Aggregate):
    """Compare a focal interval to a separately specified baseline."""

    baseline: RelativeBaseline | NamedPeriod | DateWindow


class Registry(Request):
    """Count directory entries independently of claim activity."""

    source: Literal["providers", "doctors", "drugs", "diagnoses"]
    groups: tuple[Group, ...]
    filters: tuple[Selection, ...]


class Clarification(Request):
    """Ask for the specific missing business input needed to choose a calculation."""

    focus: Literal[
        "entity",
        "period",
        "measure",
        "grouping",
        "threshold",
        "population",
        "denominator",
        "ranking",
        "baseline",
        "decision_definition",
        "other",
    ]
    question: str
    evidence: str


class Unavailable(Request):
    """Identify the observation or operation missing from the claims catalog."""

    gap: Literal[
        "payments",
        "patient_identity",
        "clinical_outcomes",
        "staffing",
        "contracts",
        "appointments",
        "inventory",
        "event_valuation",
        "line_amounts",
        "registry_history",
        "unsupported_statistic",
        "other",
    ]
    explanation: str = Field(
        description="Explain the missing source or operation in terms of the analyst's request."
    )
    evidence: str = Field(
        description="Copy the analyst's words naming the missing observation or statistic. A phrase from the catalog or these instructions is invalid."
    )


class Restricted(Request):
    """Identify a protected text or modification request that reached the planner."""

    category: Literal["clinical_text", "stored_change"]


MENU = {
    "aggregate": (Aggregate, "Summarize one reporting window by any requested groups or entities."),
    "ranking": (
        Ranking,
        "Rank an entity overall or in each partition. Specify the measure determining the order separately from displayed measures.",
    ),
    "share": (Share, "Show a numerator, eligible denominator and percentage overall or per group."),
    "change": (Change, "Compare measures over two different time windows."),
    "registry": (Registry, "Count entries or break down a named registry, including unused entries."),
    "clarify": (Clarification, "Ask for one missing business choice the analyst can identify."),
    "unavailable": (
        Unavailable,
        "Identify missing data or a calculation outside the supported reporting catalog.",
    ),
    "restricted": (Restricted, "Decline protected clinical text or edits to stored records."),
}


def _dates(window: DateWindow | NamedPeriod, path: RolePath) -> tuple[str, str]:
    """Translate source-verified calendar dates into inclusive ISO boundaries."""
    try:
        if isinstance(window, NamedPeriod):
            if issue := check_named(window.quote, window.year, window.month, window.quarter):
                raise IntentIssue("calendar_anchor", issue, path)
            if window.month is not None and window.quarter is not None:
                raise ValueError
            if window.quarter is not None and not 1 <= window.quarter <= 4:
                raise ValueError
            first = (
                3 * window.quarter - 2
                if window.quarter is not None
                else (window.month if window.month is not None else 1)
            )
            last = (
                first + 2
                if window.quarter is not None
                else (window.month if window.month is not None else 12)
            )
            start, end = (
                date(window.year, first, 1),
                date(window.year, last, monthrange(window.year, last)[1]),
            )
        else:
            start, end = date.fromisoformat(window.start), date.fromisoformat(window.end)
            anchors = written_dates(window.quote)
            if not anchors and not any(len(n) == 4 for n in _numbers(window.quote)):
                raise IntentIssue(
                    "calendar_anchor",
                    "An explicit interval needs a named calendar anchor in the question. Use the relative kind and unit for a window relative to the cutoff.",
                    path,
                )
            if (len(anchors) >= 2 and (start, end) != (anchors[0], anchors[-1])) or (
                len(anchors) == 1 and anchors[0] not in (start, end)
            ):
                raise IntentIssue(
                    "calendar_anchor",
                    "Use the date endpoints written in the citation. Record any exclusive endpoint separately.",
                    path,
                )
            if window.bounds in {"exclude_start", "exclude_both"}:
                start += timedelta(days=1)
            if window.bounds in {"exclude_end", "exclude_both"}:
                end -= timedelta(days=1)
    except IntentIssue:
        raise
    except (ValueError, OverflowError):
        raise IntentIssue("date_bounds", "Use inclusive ISO start and end dates.", path) from None
    if start > end:
        raise IntentIssue("date_bounds", "The first date must precede or equal the last date.", path)
    return start.isoformat(), end.isoformat()


def _numbers(citation: str) -> list[str]:
    """Read numerical evidence without interpreting any business wording."""
    return "".join(ch if ch.isascii() and ch.isdigit() else " " for ch in citation).split()


def _window(value, as_of: date) -> dict:
    """Lower one calendar window after verifying its anchor, units and count."""
    path = ("population", "window")
    if value is None:
        return {"period": "all"}
    if isinstance(value, (DateWindow, NamedPeriod)):
        start, end = _dates(value, path)
        return {"period": "explicit", "start_date": start, "end_date": end}
    if isinstance(value, RollingDays):
        if issue := check_relative(value.quote, "day", value.trailing_days):
            raise IntentIssue("calendar_quantity", issue, path)
        if not 1 <= value.trailing_days <= 3650:
            raise IntentIssue("window_length", "Use between 1 and 3650 consecutive days.", path)
        return {"period": "rolling_days", "periods": value.trailing_days}
    numbers = _numbers(value.quote)
    if any(len(number) == 4 and int(number) != value.count for number in numbers):
        raise IntentIssue(
            "calendar_anchor",
            "A named year in the window citation requires an anchored calendar period or explicit bounds. A relative window is measured from the reference date.",
            path,
        )
    if value.count < 1 or value.count > (3650 if value.unit == "day" else 120):
        raise IntentIssue("period_count", "Choose a count within the supported calendar range.", path)
    if issue := check_relative(value.quote, value.unit, value.count):
        raise IntentIssue("calendar_quantity", issue, path)
    if value.kind == "to_date":
        if value.count != 1:
            raise IntentIssue(
                "period_count", "A to-date window refers to one current calendar period.", path
            )
        if value.unit == "day":
            return {"period": "explicit", "start_date": as_of.isoformat(), "end_date": as_of.isoformat()}
        return {"period": value.unit + "_to_date"}
    return {
        "period": "last_" + value.unit + "s",
        "periods": value.count,
    }


def _cited(record: Record, question: str, issues: list, path: RolePath = ()) -> Record:
    """Verify each explicit role's evidence against the admitted question and collect missing spans."""
    updates = {}
    for key in type(record).model_fields:
        value = getattr(record, key)
        here = (*path, key)
        if (
            key in ("quote", "evidence", "rank_quote", "presentation_quote", "relationship_quote")
            and value is not None
        ):
            if value.strip() and value in question:
                continue
            if (
                len(value) >= 3
                and (value[0], value[-1]) in {('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’")}
                and value[1:-1].strip()
                and value[1:-1] in question
            ):
                updates[key] = value[1:-1]
            else:
                optional = path in {
                    ("population", "clock"),
                    ("population", "window"),
                    ("population", "valuation"),
                    ("population", "current_state"),
                    ("population", "links"),
                }
                issues.append(path if optional else here)
        elif isinstance(value, Record):
            updates[key] = _cited(value, question, issues, here)
        elif isinstance(value, tuple):
            updates[key] = tuple(
                _cited(child, question, issues, (*here, i)) if isinstance(child, Record) else child
                for i, child in enumerate(value)
            )
    return record.model_copy(update=updates)


def _unique(items, attr: str, path: RolePath, *, required: bool = False) -> list[str]:
    """Read ordered role identifiers and reject duplicates or a missing mandatory role."""
    values = [getattr(item, attr) for item in items]
    if required and not values:
        raise IntentIssue("missing_role", "Choose the requested analytical measure.", path)
    if len(values) != len(set(values)):
        raise IntentIssue("duplicate_role", "Represent each requested role only once.", path)
    return values


def _conditions(items, path: RolePath) -> list[DimensionFilter]:
    """Convert validated, nonempty categorical selections to compiler conditions."""
    for i, selection in enumerate(items):
        if (
            selection.dimension in TIME_DIMENSIONS
            or not selection.values
            or any(not term.strip() for term in selection.values)
        ):
            raise IntentIssue(
                "filter_value", "Select a non-time dimension and its named alternatives.", (*path, i)
            )
    return [s.predicate() for s in items]


def _groups(items, path: RolePath) -> list[str]:
    """Check that the requested grouping keys define a supported output grain."""
    groups = _unique(items, "dimension", path)
    if len(set(groups) & TIME_DIMENSIONS) > 1:
        raise IntentIssue("multiple_grains", "Choose one reporting time grain for the rows.", path)
    return groups


def _lower(record, as_of):
    """Translate the immutable business decision into the calculation compiler's typed vocabulary."""
    if isinstance(record, Clarification):
        if not record.question.strip():
            raise IntentIssue(
                "missing_question", "Ask for the specific business input that is missing.", ("question",)
            )
        return Plan.query(action="clarify", reason=record.question.strip())
    if isinstance(record, Restricted):
        return Plan.query(action="refuse", reason=RESTRICTIONS[record.category])
    if isinstance(record, Unavailable):
        reason = GAPS.get(record.gap, record.explanation.strip())
        if not reason:
            raise IntentIssue(
                "missing_explanation", "Name the unavailable business observation.", ("explanation",)
            )
        return Plan.query(action="unsupported", reason=reason)
    if isinstance(record, Registry):
        groups = _groups(record.groups, ("groups",))
        filters = _conditions(record.filters, ("filters",))
        available = REGISTRY_DIMENSIONS[record.source]
        if set(groups) - available or {f.dimension for f in filters} - available:
            raise IntentIssue(
                "registry_role",
                "Use attributes of the selected registry.",
                ("source",),
                ("groups",),
                ("filters",),
            )
        return Plan.query(
            source=record.source, metrics=["entity_count"], dimensions=groups, filters=filters
        )

    pop = record.population
    if pop.valuation and pop.valuation.basis in ("at_decision", "paid", "itemized"):
        gap = {"at_decision": "event_valuation", "paid": "payments", "itemized": "line_amounts"}[
            pop.valuation.basis
        ]
        return Plan.query(action="unsupported", reason=GAPS[gap])
    filters = _conditions(pop.filters, ("population", "filters"))
    if isinstance(record, Ranking):
        metrics = _unique(record.display, "metric", ("display",), required=True)
        within = _groups(record.within, ("within",))
        if record.entity.dimension in within:
            raise IntentIssue(
                "rank_partitions",
                "The competing entity must be distinct from its partitions.",
                ("entity",),
                ("within",),
            )
        if not 1 <= record.places <= result_limit():
            raise IntentIssue("rank_limit", f"Choose between 1 and {result_limit():,} places.", ("places",))
        groups = [*within, record.entity.dimension]
        extra = {
            "rank": record.direction,
            "limit": record.places,
            "rank_within": within,
            "order_metric": record.order_by.metric,
        }
        measure_roles = [record.order_by.metric, *metrics]
    else:
        metrics = _unique(record.measures, "metric", ("measures",), required=True)
        measure_roles = metrics
        groups = _groups(record.groups, ("groups",))
        extra = {}
    if "entity_count" in measure_roles:
        field = "display" if isinstance(record, Ranking) else "measures"
        raise IntentIssue(
            "measure_source",
            "Fact calculations use claim or visit measures. A directory total uses the registry operation.",
            (field,),
            ("operation",),
            *([("order_by",)] if isinstance(record, Ranking) else []),
        )
    if isinstance(record, Share):
        within = _groups(record.denominator_by, ("denominator_by",))
        if not set(within) <= set(groups):
            raise IntentIssue(
                "denominator_grain",
                "Every denominator boundary must be in the output groups.",
                ("groups",),
                ("denominator_by",),
            )
        subset = _conditions(record.numerator_filters, ("numerator_filters",))
        if set(groups) == set(within) and not subset:
            raise IntentIssue(
                "numerator_scope",
                "Identify the part by a numerator-only condition or by additional output groups.",
                ("numerator_filters",),
                ("denominator_by",),
                ("groups",),
                ("population", "current_state"),
                ("population", "filters"),
            )
        if "average_amount_sgd" in metrics:
            raise IntentIssue(
                "share_measure",
                "A share of spending uses submitted totals and a volume share uses counts.",
                ("measures",),
            )
        extra = {"share": True, "share_within": within, "numerator_filters": subset}
    elif isinstance(record, Change):
        if not pop.window:
            raise IntentIssue(
                "comparison_window", "A period change needs a focal time window.", ("population", "window")
            )
        if isinstance(record.baseline, (DateWindow, NamedPeriod)):
            start, end = _dates(record.baseline, ("baseline",))
            extra = {"comparison": "explicit", "baseline_start_date": start, "baseline_end_date": end}
        else:
            extra = {"comparison": record.baseline.kind}
    status = pop.current_state.state if pop.current_state else "all"
    if pop.clock:
        if pop.clock.source != "visit_date" and pop.window and pop.clock.quote == pop.window.quote:
            raise IntentIssue(
                "clock_support",
                "Cite the actual action or effective decision separately from the period. Leave the activity clock null when only the calendar is specified.",
                ("population", "clock"),
                ("population", "current_state"),
            )
        basis = CLOCKS[pop.clock.source][0]
    else:
        basis = _default_clock(record)
    plan = Plan.query(
        metrics=metrics,
        dimensions=groups,
        status=status,
        date_basis=basis,
        filters=filters,
        whole_claim_links=pop.links is None or pop.links.display == "all_attached",
        linked_display_scope="any_condition"
        if pop.links and pop.links.display == "evidence_bearing"
        else "all_conditions",
        linked_filter_scope=pop.links.eligibility if pop.links else "same_claim",
        numerator_link_scope=pop.links.numerator if pop.links else "same_claim",
        **_window(pop.window, as_of),
        **extra,
    )
    plan.validate_query()
    return plan


def _default_clock(record):
    """Choose the catalog date from current membership and the primary or ordering measure."""
    primary = record.order_by if isinstance(record, Ranking) else next(iter(record.measures), None)
    state = record.population.current_state
    if state and state.state == "approved" and primary and primary.metric != "visit_count":
        return "approval"
    return "visit"


def _canonical_date(record, question):
    """Represent an equivalent date inferred from status or period evidence as the catalog default."""
    population = getattr(record, "population", None)
    if population is None or population.clock is None:
        return record
    clock = population.clock
    if CLOCKS[clock.source][0] != _default_clock(record) or clock.occurrence == "action_taken":
        return record
    inherited = (population.current_state, population.window)
    if not any(role and role.quote == clock.quote and role.quote in question for role in inherited):
        return record
    return record.model_copy(update={"population": population.model_copy(update={"clock": None})})


class AcceptedIntent(Record):
    """Freeze the complete verified decision before binding entity references or compiling SQL."""

    operation: str
    decision: Share | Change | Aggregate | Ranking | Registry | Clarification | Unavailable | Restricted
    as_of: date
    catalog_version: str = CATALOG_VERSION

    @model_validator(mode="after")
    def check_schema_version(self):
        """Prevent a saved operation from being interpreted with an unrelated schema or catalog."""
        if (
            self.catalog_version != CATALOG_VERSION
            or self.operation not in MENU
            or type(self.decision) is not MENU[self.operation][0]
        ):
            raise ValueError("The saved contract does not match this operation and catalog version.")
        return self

    @classmethod
    def from_capture(cls, captured: dict) -> "AcceptedIntent":
        """Deserialize the saved accepted contract for offline lowering without consulting a model."""
        if "catalog_version" not in captured:
            raise ValueError("A saved contract must identify its catalog version.")
        decision = captured.get("decision") or {}
        population = decision.get("population") or {}
        clock = population.get("clock") or {}
        if "kind" in clock and "source" not in clock:
            if clock["kind"] == "visit" and set(clock) == {"kind", "quote"}:
                source = "visit_date"
            elif (
                clock["kind"] in {"effective_decision", "observed_action"}
                and set(clock) == {"kind", "decision", "quote"}
                and clock["decision"] in {"approval", "rejection", "void"}
            ):
                prefix = "recorded" if clock["kind"] == "observed_action" else "effective"
                source = f"{prefix}_{clock['decision']}"
            else:
                raise ValueError("The saved clock is not a supported previous reporting date.")
            population = {**population, "clock": {"source": source, "quote": clock["quote"]}}
            captured = {**captured, "decision": {**decision, "population": population}}
        record = cls.model_validate(captured)
        record.lower()
        return record

    @property
    def presentation(self) -> str:
        """Return the requested view independently of the analytical operation."""
        return self.decision.presentation

    @property
    def identity_modes(self) -> dict[tuple[str, int], Multiplicity]:
        """Associate each lowered population or numerator selection with its identity semantics."""
        if isinstance(self.decision, Registry):
            shared = self.decision.filters
        elif hasattr(self.decision, "population"):
            shared = self.decision.population.filters
        else:
            return {}
        numerator = self.decision.numerator_filters if isinstance(self.decision, Share) else ()
        return {
            (role, i): condition.identity
            for role, items in (("population", shared), ("numerator", numerator))
            for i, condition in enumerate(items)
        }

    @property
    def defaults(self) -> tuple[str, ...]:
        """List the semantic defaults used for a calculation with omitted business roles."""
        if isinstance(self.decision, Registry):
            return ("current_registry",)
        if not hasattr(self.decision, "population"):
            return ()
        pop = self.decision.population
        choices = ["latest_visible_claim"]
        if not pop.current_state:
            choices.append("all_current_states")
        if not pop.window:
            choices.append("all_visible_history")
        if not pop.clock:
            choices.append("default_clock_" + self.lower().date_basis)
        if pop.valuation is None and {"total_amount_sgd", "average_amount_sgd"} & set(self.lower().metrics):
            choices.append("submitted_sgd_at_reference_date")
        return tuple(choices)

    def lower(self) -> Plan:
        """Construct a fresh compiler plan without mutating the accepted interpretation."""
        return _lower(self.decision, self.as_of)


def accept(operation: str, record: Request, question: str, as_of: date, grounding=None) -> AcceptedIntent:
    """Collect verifiable disagreements before allocating the one scoped repair."""
    if operation not in MENU or type(record) is not MENU[operation][0]:
        raise ValueError("The submitted operation does not match its schema.")
    record = _canonical_date(record, question)
    findings = []
    if (record.presentation == "auto") != (record.presentation_quote is None):
        findings.append(
            IntentIssue(
                "presentation_source",
                "A stated view needs its own evidence. Omit the view otherwise.",
                ("presentation",),
                ("presentation_quote",),
            )
        )
    uncited = []
    record = _cited(record, question, uncited)
    if uncited:
        if grounding and any(
            path[:2] in {("population", "clock"), ("population", "current_state")} for path in uncited
        ):
            uncited = list(
                dict.fromkeys([*uncited, ("population", "clock"), ("population", "current_state")])
            )
        findings.append(
            IntentIssue(
                "source_evidence",
                "Copy the analyst's exact words for each listed field. Use null for an omitted optional role.",
                *uncited,
            )
        )
    population = getattr(record, "population", None)
    if population and grounding:
        from ..tools.role_evidence import review_decision_and_grain

        findings.extend(review_decision_and_grain(record, question))
    if population:
        clock, state = population.clock, population.current_state
        pair = (("population", "clock"), ("population", "current_state"))
        if grounding and state and len(state.quote.split()) < 2:
            findings.append(
                IntentIssue(
                    "state_clause",
                    "One decision word cannot establish current membership. Read the complete subject and predicate. "
                    "For an action taken, set the recorded clock with the actor or affected claims and set current_state null. "
                    "For a current qualification, quote the full noun phrase or status clause.",
                    *pair,
                )
            )
        elif grounding and state:
            from ..tools.grounding import _quoted

            if not _quoted(state.state, state.quote, "") and (
                not state.membership_anchor or not _quoted(state.membership_anchor, state.quote, "")
            ):
                findings.append(
                    IntentIssue(
                        "state_attachment",
                        "The cited clause lacks the selected status label or a separate record or time qualifier for a paraphrased status. "
                        "For an action by a decision-maker, use the recorded clock and omit current_state.",
                        *pair,
                    )
                )
        for index, selection in enumerate(population.filters):
            if not grounding or selection.dimension != "status":
                continue
            single_state = not selection.exclude and len(selection.values) == 1
            shares_clock = (
                clock
                and clock.source.startswith("recorded_")
                and (
                    selection.quote.casefold() in clock.quote.casefold()
                    or clock.quote.casefold() in selection.quote.casefold()
                )
            )
            if single_state or shares_clock:
                error = IntentIssue(
                    "state_in_filters",
                    "A single current status belongs in current_state only if an independent membership clause "
                    "supports it. Remove that generic status filter. An action taken belongs in the recorded "
                    "clock and does not require the same current status. Retain every other population condition.",
                    ("population", "filters"),
                    *pair,
                )
                error.condition_index = index
                findings.append(error)
        if clock:
            expected = (
                "visit"
                if clock.source == "visit_date"
                else ("action_taken" if clock.source.startswith("recorded_") else "effective_decision_date")
            )
            if clock.occurrence and clock.occurrence != expected:
                findings.append(
                    IntentIssue(
                        "clock_role",
                        "The reported occurrence and chosen clock disagree. A performed action uses its recorded clock. A visit uses visit_date.",
                        *pair,
                    )
                )
            if grounding and clock.source.startswith("recorded_") and len(clock.quote.split()) < 2:
                findings.append(
                    IntentIssue(
                        "action_clause",
                        "Cite the recorded action with its subject, object or historical qualifier. A lone decision word can also describe a state.",
                        *pair,
                    )
                )
            if (
                clock.source != "visit_date"
                and population.window
                and population.window.quote == clock.quote
            ):
                findings.append(
                    IntentIssue(
                        "clock_support",
                        "The clock needs the decision/action clause. The timing alone only establishes the window.",
                        *pair,
                    )
                )
            if (
                state
                and clock.source.startswith("recorded_")
                and clock.quote.strip().casefold() == state.quote.strip().casefold()
            ):
                findings.append(
                    IntentIssue(
                        "state_and_action",
                        "Give independent evidence for a standing status and for a recorded action. If only an action is stated, omit current_state.",
                        *pair,
                    )
                )
        if population.window:
            try:
                _window(population.window, as_of)
            except IntentIssue as exc:
                findings.append(exc)
    if isinstance(record, Change) and isinstance(record.baseline, (DateWindow, NamedPeriod)):
        try:
            _dates(record.baseline, ("baseline",))
        except IntentIssue as exc:
            findings.append(exc)
    if grounding:
        findings.extend(grounding.review(record, question))
    accepted = AcceptedIntent(operation=operation, decision=record, as_of=as_of)
    try:
        accepted.lower()
    except IntentIssue as exc:
        if (exc.code, exc.paths) not in {(f.code, f.paths) for f in findings}:
            findings.append(exc)
    if findings:
        paths = tuple(dict.fromkeys(path for issue in findings for path in issue.paths))
        combined = IntentIssue(findings[0].code, " ".join(dict.fromkeys(str(i) for i in findings)), *paths)
        combined.problems = tuple(
            {
                "code": i.code,
                "fields": [list(p) for p in i.paths],
                "detail": str(i),
                **({"condition_index": i.condition_index} if hasattr(i, "condition_index") else {}),
            }
            for i in findings
        )
        raise combined
    return accepted
