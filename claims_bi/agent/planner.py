"""Interpret eligible questions through a fixed, metered menu and one role-scoped repair."""

import json
import os
from datetime import date

from pydantic import ValidationError

from ..config import ConfigurationError, model_client, positive_setting
from ..telemetry.meter import PRICES, cache_writes, charge, reserve, settle, usage_counts
from ..telemetry.tracing import annotate, span
from ..tools.calendar_evidence import completed_unit
from ..domain.catalog import INSTRUCTIONS, MODEL
from ..tools.grounding import GroundingSession
from .intent import MENU, AcceptedIntent, Clarification, IntentIssue, accept
from ..tools.interface import (
    apply_correction,
    check_replacement,
    correction,
    reconsider,
    tool_menu,
    unpack,
    wire_paths,
)

MAX_OUTPUT_TOKENS = 4096


def _request(client, messages, menu, run, effort):
    """Reserve one billable turn, send the fixed function and settle any acknowledged usage."""
    request = {
        "model": run.model,
        "instructions": INSTRUCTIONS,
        "input": messages,
        "tools": menu,
        "tool_choice": "required",
        "parallel_tool_calls": False,
        "store": False,
        "max_output_tokens": positive_setting(
            "OPENAI_MAX_OUTPUT_TOKENS", 8192 if effort in {"high", "xhigh"} else MAX_OUTPUT_TOKENS, 131072
        ),
    }
    if effort != "omit":
        request.update(reasoning={"effort": effort}, include=["reasoning.encrypted_content"])
    ticket = reserve(run.model, request)
    run.model_calls += 1
    run.pending_model_attempts = getattr(run, "pending_model_attempts", 0) + 1
    with span("gen_ai.chat"):
        annotate(model=run.model, attempt=run.model_calls)
        response = client.responses.create(**request)
        settle(ticket, response.usage)
        if response.usage is not None:
            run.pending_model_attempts -= 1
        if response.usage:
            totals = usage_counts(response.usage)
            writes = cache_writes(response.usage)
            run.usage = [a + b for a, b in zip(run.usage, totals)]
            run.cache_write += writes
            if run.model in PRICES:
                run.cost_nusd += charge(totals, run.model, writes)
            annotate(
                input_tokens=totals[0], cached_tokens=totals[1], output_tokens=totals[2], model=run.model
            )
    calls = [item for item in response.output if item.type == "function_call"]
    if len(calls) != 1 or getattr(response, "status", None) == "incomplete":
        raise RuntimeError("The hosted planner did not complete a single calculation decision.")
    call = calls[0]
    messages.extend(item.model_dump(exclude_none=True) for item in response.output)
    return call


def _repair_paths(raw, error):
    """Map type-validation locations onto editable paths in the submitted object."""
    paths = []
    for item in error.errors(include_url=False, include_input=False):
        node = raw
        path = []
        for token in item["loc"]:
            if (
                isinstance(node, dict)
                and token in node
                or isinstance(node, list)
                and isinstance(token, int)
                and 0 <= token < len(node)
            ):
                path.append(token)
                node = node[token]
            elif isinstance(token, str) and token and token[0].isupper():
                continue
            else:
                path.append(token)
                break
        if path and tuple(path) not in paths:
            paths.append(tuple(path))
    return tuple(paths)


def _decode(operation, raw, question, as_of, grounding):
    """Validate fields, original citations and reference matches before accepting an operation."""
    schema = MENU[operation][0]
    try:
        record = schema.model_validate(raw)
    except ValidationError as exc:
        raise IntentIssue(
            "invalid_fields",
            "Use the declared schema types for the identified fields.",
            *_repair_paths(raw, exc),
        ) from None
    return accept(operation, record, question, as_of, grounding=grounding)


class UnverifiedContract(ValueError):
    """No sound calculation remained after the permitted planner correction."""


def _equivalent_selection(first, item, permitted):
    """Compare condition content independent of ordering and valid alternative citation spans."""
    for field in (set(first) | set(item)) - permitted - {"quote"}:
        if field == "values":
            if {v.casefold() for v in first[field]} != {v.casefold() for v in item[field]}:
                return False
        elif first.get(field) != item.get(field):
            return False
    return True


def _preserve_selections(original, repaired, increasing, writable, disputed_status):
    """An omitted reference can add a filter without losing another accepted selection."""
    paths = set(increasing)
    if disputed_status:
        paths.add(("population", "filters"))
    for path in paths:
        before, after = original["request"], repaired["request"]
        for field in path:
            before, after = before[field], after[field]
        original_items = list(enumerate(before))
        if path == ("population", "filters") and disputed_status:
            original_items = [(i, f) for i, f in original_items if i not in disputed_status]
            if any(
                f.get("dimension") == "status" and not f.get("exclude") and len(f.get("values", ())) == 1
                for f in after
            ):
                raise ValueError("The disputed status predicate remained in the generic filter list.")
        if len(original_items) > len(after):
            raise ValueError("An existing selection was removed.")
        unused = list(after)
        for index, first in original_items:
            base = (*path, index)
            permitted = {p[len(base)] for p in writable if p[: len(base)] == base and len(p) > len(base)}

            match = next(
                (i for i, item in enumerate(unused) if _equivalent_selection(first, item, permitted)), None
            )
            if match is None:
                raise ValueError("An established selection changed while adding a missing reference.")
            unused.pop(match)


def _preserve_group_keys(original, repaired, fields):
    """A disputed date breakdown may change its time grain without moving or removing other axes."""
    from .plan import TIME_DIMENSIONS

    for field in fields:
        if field not in {"groups", "within", "denominator_by"}:
            continue
        before = original["request"][field]
        after = repaired["request"][field]
        expected = [g["dimension"] for g in before if g["dimension"] not in TIME_DIMENSIONS]
        actual = [g["dimension"] for g in after if g["dimension"] not in TIME_DIMENSIONS]
        if expected != actual:
            raise ValueError("The correction changed an undisputed reporting dimension.")


def _preserve_decision_evidence(original, repaired, question):
    """Two independently supplied, cited decision clauses cannot both be discarded during repair."""
    before = original["request"].get("population") or {}
    after = repaired["request"].get("population") or {}
    clock, state = before.get("clock"), before.get("current_state")
    if not clock or not state:
        return
    left, right = clock.get("quote", ""), state.get("quote", "")
    independent = (
        left
        and right
        and left in question
        and right in question
        and left not in right
        and right not in left
    )
    if not independent:
        return
    if (
        not after.get("clock")
        and len(left.split()) > 1
        and left != (before.get("window") or {}).get("quote")
    ):
        raise ValueError("The correction discarded the separately cited activity date.")
    if (
        not after.get("current_state")
        and len(right.split()) > 1
        and state.get("state", "").casefold() in right.casefold()
    ):
        raise ValueError("The correction discarded the separately cited current qualification.")


def _unverified(issue, as_of):
    """Distinguish an unresolved registry choice from a calculation the interpreter failed to validate."""
    topics = {
        "clock": "activity date",
        "current_state": "current decision status",
        "filters": "population selection",
        "groups": "reporting groups",
        "denominator_by": "denominator groups",
        "numerator_filters": "numerator eligibility",
        "window": "reporting period",
        "baseline": "comparison period",
        "measures": "requested measures",
        "display": "displayed measures",
        "order_by": "ranking measure",
        "places": "number of places",
        "within": "ranking groups",
        "entity": "ranked entity",
    }
    topic = next((topics[part] for path in issue.paths for part in path if part in topics), "calculation")
    if issue.code == "reference_domain":
        return AcceptedIntent(
            operation="clarify",
            decision=Clarification(
                presentation="auto",
                presentation_quote=None,
                focus="entity",
                question="Which reference category did you mean for the named value? "
                + str(issue).split(".")[0]
                + ".",
                evidence="",
            ),
            as_of=as_of,
        )
    raise UnverifiedContract(
        f"I could not validate the {topic} in the proposed calculation after one correction. No analytical total was calculated."
    )


def plan_question(question: str, as_of: date, run, *, grounding=None) -> AcceptedIntent:
    """Submit the untouched question once, check cited roles and permit one bounded correction."""
    model = os.environ.get("OPENAI_MODEL") or MODEL
    effort = os.environ.get("OPENAI_REASONING_EFFORT") or "low"
    if effort not in {"omit", "none", "minimal", "low", "medium", "high", "xhigh"}:
        raise ConfigurationError("Choose a reasoning effort supported by the model, or use omit.")
    run.model, run.route = model, "formal"
    grounding = grounding or GroundingSession(run)
    contents = {"question": question, "as_of": as_of.isoformat()}
    messages = [
        {
            "role": "user",
            "content": json.dumps(contents, ensure_ascii=False),
        }
    ]
    menu = tool_menu()
    mapping = {}
    original = {}
    replacements = ()
    writable = ()
    increasing = ()
    disputed_status = set()
    temporal_groups = set()
    with model_client() as client:
        for attempt in (1, 2):
            run.path.append("interpret business roles" if attempt == 1 else "repair disputed roles")
            call = _request(client, messages, menu, run, effort)
            try:
                wire = json.loads(call.arguments)
                run.record_analysis("wire_decision", tool=call.name, wire_arguments=wire)
                if call.name != menu[0]["name"]:
                    raise ValueError
                if attempt == 1:
                    original = submission = wire
                elif replacements:
                    check_replacement(original, wire, replacements, writable)
                    submission = wire
                else:
                    submission = apply_correction(original, wire, mapping)
                    _preserve_selections(original, submission, increasing, writable, disputed_status)
                    _preserve_decision_evidence(original, submission, question)
                    _preserve_group_keys(original, submission, temporal_groups)
                operation, raw = unpack(submission)
            except (AttributeError, KeyError, IndexError, TypeError, ValueError):
                code = "invalid_submission" if attempt == 1 else "unrelated_change"
                run.record_analysis("validation", code=code, tool=call.name)
                raise UnverifiedContract(
                    "The planner did not return a valid, scoped calculation. No analytical total was calculated."
                ) from None
            run.record_analysis("tool_arguments", tool=call.name, operation=operation, arguments=raw)
            try:
                decision = _decode(operation, raw, question, as_of, grounding)
            except IntentIssue as issue:
                paths = wire_paths(issue.paths)
                run.record_analysis(
                    "validation", tool=call.name, code=issue.code, issue=str(issue), allowed_paths=paths
                )
                if attempt == 2 or not paths:
                    run.path.append("stop unverified calculation")
                    return _unverified(issue, as_of)
                writable = issue.paths
                problems = getattr(issue, "problems", ())
                temporal_groups = {
                    path[0]
                    for p in problems
                    if p["code"] == "calendar_output_grain"
                    for path in p["fields"]
                }
                disputed_status = {
                    p["condition_index"] for p in problems if p["code"] == "state_in_filters"
                }
                increasing = tuple(
                    tuple(p)
                    for problem in problems
                    if problem["code"] == "unassigned_reference"
                    for p in problem["fields"]
                    if p[-1] in {"filters", "numerator_filters"}
                )
                if ("operation",) in issue.paths:
                    replacements = (
                        ("clarify", "aggregate", "ranking", "share", "change", "registry")
                        if operation == "clarify"
                        else (operation, "registry")
                    )
                    tool = reconsider(replacements)
                    grounding.reconsidered = True
                    instruction = "Use correct_operation to submit the resolved operation. Retain the existing, supported business scope."
                else:
                    calendar = (raw.get("population") or {}).get("window") or {}
                    citation = calendar.get("quote", "")
                    unit = completed_unit(citation) if citation and citation in question else None
                    tool, mapping = correction(operation, issue.paths, previous_unit=unit)
                    if not mapping:
                        return _unverified(issue, as_of)
                    instruction = "Use correct_fields. Return replacements only for the identified paths; other values are preserved locally."
                menu = [tool]
                messages.append(
                    {
                        "type": "function_call_output",
                        "call_id": call.call_id,
                        "output": json.dumps(
                            {
                                "issue": issue.code,
                                "description": str(issue),
                                "findings": getattr(issue, "problems", ()),
                                "allowed_paths": paths,
                                "operation": operation,
                                "action": instruction,
                            }
                        ),
                    }
                )
                continue
            run.path.append("accept " + operation)
            run.record_analysis(
                "accepted_intent",
                contract=decision.model_dump(mode="json"),
                defaults=list(decision.defaults),
            )
            return decision
    raise RuntimeError("The planner could not complete the requested decision.")
