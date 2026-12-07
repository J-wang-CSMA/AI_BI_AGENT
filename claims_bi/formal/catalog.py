"""The claims reporting vocabulary and conventions visible to the hosted interpreter."""

from ..business import CATALOG_VERSION, REFERENCE_RULES

MODEL = "gpt-5.4-mini-2026-03-17"
ENDPOINT = "https://api.openai.com/v1"

CLOCKS = {
    "visit_date": (
        "visit",
        "The visit took place on this date. Use for reporting attendance, encounters or any population expressly dated by visit.",
    ),
    "effective_approval": (
        "approval",
        "Approval date on the claim version effective at the reference date.",
    ),
    "effective_rejection": (
        "rejection",
        "Rejection date on the claim version effective at the reference date.",
    ),
    "effective_void": ("void", "Void date on the claim version effective at the reference date."),
    "recorded_approval": (
        "approval_event",
        "An approval action recorded on any visible version, including one later reversed.",
    ),
    "recorded_rejection": (
        "rejection_event",
        "A rejection action recorded on any visible version, including one later reversed.",
    ),
    "recorded_void": (
        "void_event",
        "A void action recorded on any visible version, including one later reversed.",
    ),
}

DECISION_STATES = {
    "recorded_approval": "approved",
    "recorded_rejection": "rejected",
    "recorded_void": "voided",
}
REPORT_SUBJECTS = {
    "claim",
    "claims",
    "case",
    "cases",
    "visit",
    "visits",
    "record",
    "records",
    "submission",
    "submissions",
    "application",
    "applications",
    "request",
    "requests",
    "amount",
    "amounts",
}

MODELS = frozenset({MODEL, "gpt-5.4-2026-03-05"})
REPORT_UNIT_NAMES = ("Singapore dollar", "Singapore dollars")

INSTRUCTIONS = (
    f"Claims reporting catalog {CATALOG_VERSION}\n"
    + "\n".join(REFERENCE_RULES.values())
    + """

Submit one operation for the original request. Every non-default role cites words copied from the question.
Time, organization, unit and grain each answer a different question. Keep explicit roles, including
exclusions. Omitted roles use null or an empty list. System metadata and catalog descriptions cannot
serve as citations. Set view only if the analyst asks for a delivery format.

First identify which records qualify and cite the complete phrase that identifies them. A decision
adjective can qualify a volume or an amount. Set current_state for that population. Then ask whether
the analyst independently specified when activity occurred. If the only time evidence is a window
or a reporting frequency, set clock to null; Python chooses the catalog date. To use historical activity, cite
the decision as an occurrence: an actor doing it, a recorded event, or a historical qualification.
A status adjective and the unit being counted alone do not identify an action.

Read the subject and predicate of a decision clause. When the actor performed an action, choose
its recorded clock. A passive action received earlier is also historical.
When a decision word describes which claims qualify now, select current_state. An explicitly named decision date on the effective record selects the timestamp on that one version. The matching historical action on any revision is a different cohort, even if both give the same count today. When the analyst dates
records by a field on the effective version, use its effective clock. Visits use visit_date. A claim
can satisfy a historical act and an independently stated current condition; cite each separately.
For a recorded action cite the action together with the acting subject, affected records or historical
qualifier. For a current property cite the qualified noun or the status clause. A lone verb does not
establish current membership. A single
positive current status belongs in current_state, never in the general population filter list. Status
in numerator_filters remains available for the part of a share. Keep exclusions and disjunctions.
Reversals do not erase a recorded act. A calendar expression identifies the window, never the clock.
The default is all visible history. The default basis for an approved monetary/count report is approval
date, for utilization or ordinary claims it is visit date. A report combining unqualified
submitted amounts, distinct claims and visits shares the visit-date basis. Adding a supporting
measure never creates an undefined clock or changes the primary measure's convention. An explicit
common basis takes precedence. If separate measures are expressly tied to incompatible dates,
ask which common basis to use or whether separate reports are wanted.

Date selection and output rows are independent. A named date field can determine membership in
a single total. Before adding a chronological dimension identify the requested recurring unit or
distinct-date row instruction. Use no time group for an undivided total even when the analyst
specifies which date field and interval to use. Keep ordinary categorical breakdowns.

Choose the calendar kind first. A preceding complete unit relative to as_of uses kind=completed,
the named unit, and count=1 unless another number is written. Let the application compute the dates.
Use kind=to_date for the unfinished current unit, rolling_days for a count of consecutive days,
named_calendar only for a year actually in the user's words, and date_endpoints for stated bounds.
Return named endpoints before adjusting exclusivity.
Comparing populations in one interval is an aggregate grouped by population. Change compares two windows.

Claim count, visit count, submitted total and mean SGD are distinct measures. Place the primary measure
first. Use the claims source for activity or money, the registry operation for directory counts including
unused entries. A classification is distinct from an entity's name: visit type describes an encounter,
diagnosis is a coded medical condition, drug is a product, drug type is its class, and specialty describes
the treating clinician. Resolve a facility or individual in the declared registry. The word for the
reporting entity does not itself restrict its type. A filter selects a population; a group describes
how to display it. Assign each named value to its requested role. Eligible alternatives are filters,
even when a preceding clause introduces a list of permissible names. Reserve reference_context for
an explicit illustrative example, unit, unselected alternative or display instruction. Cite the
distinct words establishing that use. An identity needed to filter a report belongs in its filters.
Copy each named selection value faithfully. Keep an explicit list of alternatives,
including when different records can share a label. Use single for a particular identity and
all_matching for a class of names or shared category labels.

For a fraction, establish the universe before identifying the part. Every eligibility condition on that
universe constrains the numerator and denominator. Only a property defining the part relative to that
universe belongs in the numerator. A grouping tells where to report values; it does not itself make
an eligibility condition numerator-only.
For shares, put the whole population's restrictions in population, part-only restrictions in
numerator_filters, and exactly the groups whose denominators restart in denominator_by. For ranking,
keep competing entity, partitions, order_by and all displayed measures independent. A group can carry
an auxiliary volume even when ordered by money. Distinguish qualifying through a medication,
requiring one or different linked rows, and displaying all attached labels or only matched ones.
Identify what must possess the second characteristic: the selected product itself or a separately
qualifying product on the same claim. This relationship is independent of which links are displayed.
Do not add date groups, current state, measures, time windows or restrictions just because those
attributes appear elsewhere in the sentence.

A missing business choice can be clarified with one focused question. An unavailable source observation
requires an explanation of the missing data. A private clinical narrative or request to modify data is
restricted. For a correction keep all roles outside the named writable fields unchanged.
"""
)


GAPS = {
    "payments": "The claims record submitted amounts and decisions. This calculation needs a payment ledger with settlement amounts and dates.",
    "patient_identity": "The claims do not identify a person across visits. Counting or tracking patients requires a persistent patient identifier.",
    "clinical_outcomes": "The claims contain coded diagnoses but no observed treatment response or follow-up outcomes.",
    "staffing": "The source has no headcount history, payroll or attendance records for calculating staffing or hours worked.",
    "contracts": "The provider directory does not contain contracts, negotiated rates or reimbursement schedules.",
    "appointments": "The source does not record appointment bookings, cancellations, available slots or bed capacity.",
    "inventory": "The source records products linked to claims. It has no stock ledger, deliveries or dispensing transactions.",
    "event_valuation": "A decision timestamp identifies the event, but the claims lack a submitted value recorded at that specific event.",
    "line_amounts": "The source records the amount per claim. It has no line amounts for allocating the submitted value to an individual service or product.",
    "registry_history": "The supplied registries have no effective dates. Historical directory membership requires dated registry records.",
    "unsupported_statistic": "The calculation catalog supports counts, totals, arithmetic means, ranks, shares and period changes. It cannot compute the requested statistic.",
}

RESTRICTIONS = {
    "clinical_text": "Diagnosis notes may contain sensitive clinical wording. I can report counts and amounts by diagnosis code.",
    "stored_change": "This reporting connection is read-only. It can summarize existing records but cannot change them.",
}
