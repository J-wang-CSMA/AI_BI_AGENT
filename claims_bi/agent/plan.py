"""Typed vocabulary shared by the language model and claims query compiler."""

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ..config import result_limit


Dimension = Literal[
    "day",
    "week",
    "month",
    "quarter",
    "year",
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
Metric = Literal[
    "claim_count",
    "visit_count",
    "total_amount_sgd",
    "average_amount_sgd",
    "entity_count",
]
Source = Literal["claims", "providers", "doctors", "drugs", "diagnoses"]
Period = Literal[
    "all",
    "last_days",
    "last_weeks",
    "last_months",
    "last_quarters",
    "last_years",
    "rolling_days",
    "week_to_date",
    "month_to_date",
    "quarter_to_date",
    "year_to_date",
    "explicit",
]

TIME_DIMENSIONS = {"day", "week", "month", "quarter", "year"}
MONEY_METRICS = {"total_amount_sgd", "average_amount_sgd"}
REGISTRY_DIMENSIONS = {
    "providers": {"country", "provider", "provider_type", "region"},
    "doctors": {"doctor", "specialty"},
    "drugs": {"drug", "drug_type"},
    "diagnoses": {"diagnosis"},
}


class DimensionFilter(BaseModel):
    """Match any requested value of one business dimension."""

    model_config = ConfigDict(extra="forbid", strict=True)

    dimension: Dimension
    values: list[str]
    exclude: bool = False
    no_matches: bool = False


class Plan(BaseModel):
    """Represent one question as business concepts, without executable model text."""

    model_config = ConfigDict(extra="forbid", strict=True)

    action: Literal["query", "clarify", "refuse", "unsupported"]
    reason: str
    source: Source
    metrics: list[Metric]
    dimensions: list[Dimension]
    status: Literal["all", "approved", "rejected", "voided", "pending"]
    date_basis: Literal[
        "visit",
        "approval",
        "rejection",
        "void",
        "approval_event",
        "rejection_event",
        "void_event",
    ]
    period: Period
    periods: int
    start_date: str | None
    end_date: str | None
    countries: list[str]
    filters: list[DimensionFilter]
    rank: Literal["none", "top", "bottom"]
    order_metric: Metric | None = None
    limit: int
    comparison: Literal["none", "previous_period", "previous_year", "explicit"] = "none"
    baseline_start_date: str | None = None
    baseline_end_date: str | None = None
    share: bool = False
    share_within: list[Dimension] = Field(default_factory=list)
    numerator_filters: list[DimensionFilter] = Field(default_factory=list)
    rank_within: list[Dimension] = Field(default_factory=list)
    whole_claim_links: bool = False
    linked_display_scope: Literal["all_conditions", "any_condition"] = "all_conditions"
    linked_filter_scope: Literal["same_claim", "same_link"] | None = None
    numerator_link_scope: Literal["same_claim", "same_link"] | None = None

    @classmethod
    def query(cls, **fields: object) -> "Plan":
        """Construct a query with the ordinary all-claims defaults for internal callers."""
        values = {
            "action": "query",
            "reason": "",
            "source": "claims",
            "metrics": ["claim_count"],
            "dimensions": [],
            "status": "all",
            "date_basis": "visit",
            "period": "all",
            "periods": 1,
            "start_date": None,
            "end_date": None,
            "countries": [],
            "filters": [],
            "rank": "none",
            "limit": 0,
        }
        return cls.model_validate({**values, **fields})

    def validate_query(self) -> None:
        """Reject combinations that cannot represent the requested grain or time basis."""
        if self.action != "query":
            raise ValueError("Only a query plan can be compiled.")
        if not self.metrics or len(self.metrics) != len(set(self.metrics)):
            raise ValueError("Choose at least one metric and include each metric once.")
        if (
            len(self.dimensions) != len(set(self.dimensions))
            or len(set(self.dimensions) & TIME_DIMENSIONS) > 1
        ):
            raise ValueError("Each dimension can occur once, with one time grain per query.")
        if self.rank != "none" and (not self.dimensions or not 1 <= self.limit <= result_limit()):
            raise ValueError("A ranking needs a grouping and a positive limit within CLAIMS_MAX_ROWS.")
        if self.rank == "none" and self.limit != 0:
            raise ValueError("Use a limit of zero when returning the full breakdown.")
        if self.order_metric and self.rank == "none":
            raise ValueError("An ordering measure requires a ranking.")
        if self.order_metric and (self.order_metric == "entity_count") != (self.source != "claims"):
            raise ValueError("The ordering measure must belong to the selected source.")
        if any(len(code) != 2 or not code.isascii() or not code.isalpha() for code in self.countries):
            raise ValueError("Countries must be two-letter ISO codes.")
        if any(
            (not item.values and not item.no_matches) or item.dimension in TIME_DIMENSIONS
            for item in [*self.filters, *self.numerator_filters]
        ):
            raise ValueError(
                "Use a date period for time filters and non-empty values for other filters."
            )
        if self.period.startswith("last_") or self.period == "rolling_days":
            maximum = 3650 if self.period in {"last_days", "rolling_days"} else 120
            if not 1 <= self.periods <= maximum:
                raise ValueError(f"Choose between 1 and {maximum} periods.")
        if self.period == "explicit":
            if not self.start_date or not self.end_date:
                raise ValueError(
                    "An explicit period needs both an inclusive start and an inclusive end."
                )
            if date.fromisoformat(self.start_date) > date.fromisoformat(self.end_date):
                raise ValueError("The start must be on or before the end.")
        elif self.start_date is not None or self.end_date is not None:
            raise ValueError("Explicit dates apply only to an explicit period.")
        self._validate_analysis()
        dimensions = set(self.dimensions) | {
            item.dimension for item in [*self.filters, *self.numerator_filters]
        }
        if self.countries:
            dimensions.add("country")
        if self.source == "claims":
            if "entity_count" in self.metrics:
                raise ValueError("Use claim or visit counts for the claims population.")
        else:
            if self.metrics != ["entity_count"] or dimensions - REGISTRY_DIMENSIONS[self.source]:
                raise ValueError("This registry supports entity counts by its own attributes.")
            if self.period != "all" or self.status != "all" or self.date_basis != "visit":
                raise ValueError("The registry has no effective dates or claim decision status.")

    @property
    def sorting_measure(self) -> Metric:
        """Return the declared ordering, accepting the original plan encoding for saved replays."""
        return self.order_metric or self.metrics[0]

    @property
    def calculation_metrics(self) -> list[Metric]:
        """Include a private sorting measure when it is needed only for ordering."""
        return list(dict.fromkeys([*self.metrics, *([self.order_metric] if self.order_metric else [])]))

    def share_population(self) -> tuple["Plan", list[list[DimensionFilter]]]:
        """Select numerator rows and decide which link predicates can match different records."""
        filters = [*self.filters, *self.numerator_filters]
        memberships = []
        for family in ({"drug", "drug_type"}, {"diagnosis"}):
            numerator = [f for f in self.numerator_filters if f.dimension in family and not f.exclude]
            if not numerator or self.numerator_link_scope is None:
                continue
            if self.numerator_link_scope == "same_claim":
                memberships.extend([[f] for f in numerator])
                filters = [f for f in filters if f not in numerator or f in self.filters]
            elif self.whole_claim_links or self.linked_filter_scope == "same_claim":
                shared = [f for f in self.filters if f.dimension in family and not f.exclude]
                memberships.append([*shared, *numerator])
        return self.model_copy(update={"filters": filters}), memberships

    def _validate_analysis(self) -> None:
        """Check which populations, denominators and ranking groups a derived measure uses."""
        for partitions in (self.rank_within, self.share_within):
            if len(partitions) != len(set(partitions)) or not set(partitions).issubset(self.dimensions):
                raise ValueError("Each partition dimension must appear once in the breakdown.")
        if self.rank_within and (
            self.rank == "none" or not set(self.dimensions) - set(self.rank_within)
        ):
            raise ValueError("Within-group ranking needs a ranked dimension and a separate partition.")
        if self.comparison != "none":
            if self.period == "all" or self.source != "claims":
                raise ValueError("A period comparison needs a bounded claim activity window.")
            if self.rank != "none" or self.share:
                raise ValueError("Choose a period comparison without an additional ranking or share.")
        if self.comparison == "explicit":
            if not self.baseline_start_date or not self.baseline_end_date:
                raise ValueError("An explicit baseline needs both inclusive dates.")
            if date.fromisoformat(self.baseline_start_date) > date.fromisoformat(self.baseline_end_date):
                raise ValueError("The baseline must start on or before it ends.")
        elif self.baseline_start_date is not None or self.baseline_end_date is not None:
            raise ValueError("Use explicit comparison mode for named baseline dates.")
        if self.share:
            if self.rank != "none" or "average_amount_sgd" in self.metrics:
                raise ValueError("Shares support counts and total amounts without a ranking.")
            if set(self.dimensions) == set(self.share_within) and not self.numerator_filters:
                raise ValueError("Specify a numerator category or a breakdown for the share.")
        elif self.share_within or self.numerator_filters:
            raise ValueError("Numerator filters and denominator grouping belong to a share.")
