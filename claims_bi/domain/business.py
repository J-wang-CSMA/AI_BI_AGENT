"""Version the definitions that affect a published claims figure."""

CATALOG_VERSION = "1.0"
REPORT_CURRENCY = "SGD"
FX_SCALE = 12
MONEY_SCALE = 2
SNAPSHOT_ORDER = (
    "loaded_at", "voided_on", "rejected_on", "approved_on", "claim_amt", "grand_total",
    "provider_id", "doctor_id", "visit_date", "currency_code", "currency_rate", "visit_type",
)
DECISION_PRECEDENCE = ("voided", "rejected", "approved")
REFERENCE_RULES = {
    "snapshot": "Count each claim ID once per reporting group using the latest version visible at the reference date. "
                "Break equal load times by descending " + ", ".join(SNAPSHOT_ORDER[1:]) + ", with nulls last.",
    "decision": "The latest visible decision establishes current status. For simultaneous decisions use "
                + ", ".join(DECISION_PRECEDENCE) + " in that order. Without an observable decision a claim is pending.",
    "events": "Historical decision activity includes reversals. Value a historical cohort at the latest visible "
              "submitted amount. Amount at the instant of a decision requires a missing valuation record.",
    "visits": "A visit is a distinct claim whose visit date is known and no later than the reference date. "
              "Adding visit count as a supporting measure preserves the eligibility of every other measure.",
    "conversion": f"Report submitted claim amount in {REPORT_CURRENCY}. Keep native amounts and divide other "
                  f"currencies by a positive finite units-per-{REPORT_CURRENCY} rate. Convert at {FX_SCALE} decimal "
                  f"places, aggregate, then display {MONEY_SCALE} decimal places.",
    "missing": "Include missing conversion in volume and FX coverage. An absent bucket has zero count and total. "
               "An empty average, zero denominator or observed population with no usable amounts has no value.",
    "links": "Deduplicate one claim per displayed code. Several different categories can describe the same claim. "
             "Eligibility on separate medication rows is different from a required match on one row.",
    "registry": "Count distinct registered entities, including those without claims. Resolve names only in their "
                "declared registry. Lookups are typed and numeric codes allow leading zeroes.",
    "rank": "Rank by the unrounded ordering measure. Exclude unnamed candidates, disclose unmatched coverage and "
            "break ties by category keys then identifiers. Start a new ranking in each named partition.",
    "period": "Use the reference date. Complete calendar periods exclude the current period. Weeks start on "
              "Monday. A rolling window includes the reference date. Align comparison buckets by position.",
}
