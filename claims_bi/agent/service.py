"""Execute the typed planner's accepted decision through one shared gateway."""

from datetime import date

from ..sql.analytics import compile_query
from ..sql.database import execute
from ..presentation.render import build_report
from ..telemetry.tracing import annotate, span
from ..presentation.views import present
from ..tools.binding import AmbiguousIdentity, bind


def answer(question: str, as_of: date, run) -> dict:
    """Admit the original wording locally before it can reach any model or lookup."""
    from ..privacy.policy import assess

    with span("agent.privacy"):
        decision = assess(question)
    if decision.outcome != "allow":
        run.route = "privacy"
        if decision.reason == "protected_text":
            run.path.append("protect diagnosis notes")
        elif decision.reason == "stored_write":
            run.path.append("enforce read-only access")
        else:
            run.path.append("clarify access locally")
        return run.finish(decision.outcome, decision.answer)

    from ..tools.grounding import GroundingSession
    from .planner import UnverifiedContract, plan_question

    run.route = "general"
    run.path.extend(["admit analytical request", "interpret question"])
    grounding = GroundingSession(run)
    with span("agent.plan"):
        try:
            decision = plan_question(question, as_of, run, grounding=grounding)
        except UnverifiedContract as exc:
            return run.finish("error", str(exc))
    return execute_decision(decision, as_of, run, grounding=grounding)


def execute_decision(decision, as_of: date, run, *, grounding=None) -> dict:
    """Run a saved or freshly accepted intent without access to the analyst's question."""
    plan = decision.lower()
    if plan.action != "query":
        run.path.append("explain limitation")
        return run.finish(
            {"clarify": "clarify", "unsupported": "unsupported", "refuse": "restricted"}[plan.action],
            plan.reason,
        )
    run.plan = plan.model_dump()
    run.requested_format = run.requested_format or decision.presentation
    for name, start in (("reporting", plan.start_date), ("baseline", plan.baseline_start_date)):
        if start and date.fromisoformat(start) > as_of:
            run.path.append("check observation window")
            return run.finish(
                "unsupported",
                f"The {name} period starts after {as_of.isoformat()}. "
                "No observations from that period were available at the reference date.",
            )
    absent = []
    with span("agent.validate"):
        run.path.append("validate analytical roles")
        try:
            plan = bind(
                plan, decision.identity_modes, run, grounding.resolved if grounding else None, absent
            )
        except AmbiguousIdentity as exc:
            return run.finish("clarify", str(exc))
        run.compiled_plan = plan.model_dump()
        run.record_analysis("resolved", plan=run.compiled_plan)
    with span("agent.compile"):
        run.path.append("compile accepted calculation")
        sql = compile_query(plan, as_of)
    run.path.append("check SQL and execute")
    result = execute(sql)
    run.record_query(result, sql)
    if not result["ok"]:
        return run.finish("error", result["error"])
    with span("agent.render"):
        run.path.append("format rows")
        report = build_report(plan, result, as_of, run.display_labels)
        for axis, value in dict.fromkeys(absent):
            report.notes.append(f"The {axis.replace('_', ' ')} registry had no match for {value}.")
    with span("agent.presentation"):
        text, view = present(
            run.requested_format, report, plan, result, as_of, run.statements, run.path, run.display_labels
        )
        run.delivered_format = view.format
    annotate(outcome="answered", rows=len(result["rows"]), view=view.format)
    return run.finish(
        "answered", text, result, presentation=view.fields() if view.requested != "auto" else None
    )
