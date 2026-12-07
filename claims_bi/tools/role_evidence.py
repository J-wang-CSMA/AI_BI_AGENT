"""Validate evidence for an interpreted decision occurrence and a requested calendar breakdown."""

from ..agent.plan import TIME_DIMENSIONS
from .calendar_evidence import UNITS, tokens
from ..domain.catalog import DECISION_STATES, REPORT_SUBJECTS


def _bare_status_description(clock) -> bool:
    """Recognize a canonical status attached only to the report subject in a submitted event citation."""
    status = DECISION_STATES.get(clock.source)
    if not status:
        return False
    words = [w for w in tokens(clock.quote) if w not in {"a", "an", "the"}]
    return bool(words and words[0] == status and words[1:] and set(words[1:]) <= REPORT_SUBJECTS)


def _calendar_output_cue(group, population, question) -> bool:
    """Require an output unit or row instruction distinct from a field name and standalone interval."""
    words = tokens(group.quote)
    if not words:
        return False
    clock = population.clock.quote if population.clock else ""
    interval = population.window.quote if population.window else ""
    output_units = {UNITS.get(word, {"annually": "year", "yearly": "year"}.get(word)) for word in words}
    remaining = question
    for anchor in (clock, interval):
        if anchor:
            remaining = remaining.replace(anchor, "", 1)
    inside_anchor = group.quote not in remaining and any(
        group.quote in anchor for anchor in (clock, interval)
    )
    cadence = {"daily", "weekly", "monthly", "quarterly", "annually", "yearly"}
    if group.dimension in output_units and (not inside_anchor or cadence.intersection(words)):
        return True
    cue = group.row_cue
    if not cue or cue not in group.quote or cue not in remaining:
        return False
    evidence = tokens(cue)
    if len(evidence) < 2 and not set(evidence).intersection({"per", "each", "every"}):
        return False
    return (
        group.dimension in output_units
        or group.dimension == "day"
        and bool({"date", "dates"}.intersection(words))
    )


def review_decision_and_grain(record, question):
    """Find local evidence conflicts without selecting an operation or modifying a report."""
    from ..agent.intent import IntentIssue, Ranking, Share

    findings = []
    population = record.population
    clock = population.clock
    if clock and _bare_status_description(clock):
        findings.append(
            IntentIssue(
                "event_needs_occurrence",
                "The recorded-action citation contains only a status adjective and the counted object. "
                "For a status-defined population set current_state and use the catalog default date unless a date field is explicit. "
                "If a historical action is intended, cite words establishing its actor, event or historical setting.",
                ("population", "clock"),
                ("population", "current_state"),
            )
        )
    if isinstance(record, Ranking):
        fields = [(("entity",), [record.entity]), (("within",), record.within)]
    else:
        fields = [(("groups",), record.groups)]
    for path, entries in fields:
        for group in entries:
            if group.dimension not in TIME_DIMENSIONS or _calendar_output_cue(group, population, question):
                continue
            related = []
            if isinstance(record, Share) and any(
                g.dimension == group.dimension for g in record.denominator_by
            ):
                related.append(("denominator_by",))
            findings.append(
                IntentIssue(
                    "calendar_output_grain",
                    "The named date field or interval establishes eligibility. It does not establish the submitted "
                    "calendar rows. Remove the unsupported time group while preserving other groups, or cite the "
                    "explicit output grain or distinct-date row instruction.",
                    path,
                    *related,
                )
            )
            break
    return findings
