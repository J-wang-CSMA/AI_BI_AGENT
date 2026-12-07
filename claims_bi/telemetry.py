"""Record local, content-free OpenTelemetry spans when a traced launcher enables them."""

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar


_active = ContextVar("claims_trace", default=None)
_noop = nullcontext()
_stages = frozenset(
    """
    agent.request sql.request agent.privacy agent.routing agent.plan gen_ai.chat
    tool.resolve_entity tool.resolve_period tool.check_reference agent.validate agent.repair agent.compile agent.render
    agent.presentation agent.export agent.interpretation agent.specialist
    db.policy db.connect db.prepare db.execute db.fetch db.serialize
    """.split()
)
_counts = {
    "attempt",
    "attempts",
    "input_tokens",
    "output_tokens",
    "cached_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
    "rows",
    "columns",
    "matches",
    "tool_calls",
    "operator_count",
}
_labels = {
    "cost_status": {"pending", "settled", "unpriced"},
    "view": {"auto", "text", "number", "table", "chart", "dashboard"},
    "outcome": {"answered", "query", "clarify", "restricted", "unsupported", "error", "refuse", "ok"},
    "route": {"local", "general", "formal", "specialist", "privacy", "claims", "registry", "comparisons",
              "share", "ranking", "comparison", "interpretation"},
    "tool": {
        "resolve_entity",
        "resolve_period",
        "submit_plan",
        "submit_registry_count",
        "ask_for_detail",
        "submit_ranking",
        "submit_share",
        "submit_change",
        "explain",
        "submit_interpretation",
    },
}
_operator_types = frozenset(
    """
    UNGROUPED_AGGREGATE HASH_GROUP_BY PERFECT_HASH_GROUP_BY TABLE_SCAN SEQ_SCAN COLUMN_DATA_SCAN
    FILTER PROJECTION WINDOW HASH_JOIN NESTED_LOOP_JOIN BLOCKWISE_NL_JOIN PIECEWISE_MERGE_JOIN
    CROSS_PRODUCT ORDER_BY TOP_N LIMIT STREAMING_LIMIT EMPTY_RESULT UNION CTE CTE_SCAN
    DELIM_SCAN DELIM_JOIN LEFT_DELIM_JOIN RIGHT_DELIM_JOIN DUMMY_SCAN DISTINCT
    """.split()
)


def _attributes(fields):
    """Admit numerical measurements and predefined labels before they enter the SDK."""
    safe = {}
    for key, value in fields.items():
        if key in _counts and type(value) is int and value >= 0:
            safe[key] = value
        elif key in _labels and isinstance(value, str) and value in _labels[key]:
            safe[key] = value
        elif key == "model" and isinstance(value, str):
            safe[key] = (
                value
                if value in {"gpt-6-luna", "gpt-5.4-mini-2026-03-17", "gpt-4.1-mini", "gpt-4o-mini"}
                else "configured"
            )
        elif key == "profile_available" and isinstance(value, bool):
            safe[key] = value
    return safe


def span(name: str, **fields):
    """Return a child span, or a shared no-op context on the standard path."""
    session = _active.get()
    if session is None:
        return _noop
    if name not in _stages:
        raise ValueError("Unknown telemetry stage name.")
    return _record(session, name, fields)


@contextmanager
def _record(session, name, fields):
    """Start a content-free SDK span and mark any propagated failure."""
    tracer, api, _ = session
    attributes = _attributes(fields)
    kind = api.SpanKind.INTERNAL
    if name == "gen_ai.chat":
        kind = api.SpanKind.CLIENT
        attributes.update({"gen_ai.operation.name": "chat", "gen_ai.provider.name": "openai"})
    elif name == "db.execute":
        kind = api.SpanKind.CLIENT
        attributes.update({"db.system.name": "duckdb", "db.operation.name": "SELECT"})
    with tracer.start_as_current_span(
        name,
        kind=kind,
        attributes=attributes,
        record_exception=False,
        set_status_on_exception=False,
    ) as active_span:
        try:
            yield
        except BaseException:
            active_span.set_status(api.StatusCode.ERROR)
            raise


def annotate(**fields) -> None:
    """Attach allowlisted measurements to the active stage."""
    session = _active.get()
    if session:
        api = session[1]
        current = api.get_current_span()
        if not current.is_recording():
            return
        safe = _attributes(fields)
        if current.name == "gen_ai.chat":
            for label, attr in (
                ("input_tokens", "gen_ai.usage.input_tokens"),
                ("output_tokens", "gen_ai.usage.output_tokens"),
                ("model", "gen_ai.request.model"),
            ):
                if label in safe:
                    safe[attr] = safe.pop(label)
        current.set_attributes(safe)
        if fields.get("outcome") == "error":
            current.set_status(api.StatusCode.ERROR)


def trace_id() -> str | None:
    """Return the opaque correlation ID while a traced request is active."""
    session = _active.get()
    if session:
        current = session[1].get_current_span()
        if current.is_recording():
            return f"{current.get_span_context().trace_id:032x}"
    return None


def operators_enabled() -> bool:
    """Run operator profiling only when a traced session explicitly requests it."""
    session = _active.get()
    return bool(session and session[2] and session[1].get_current_span().is_recording())


def record_operators(profile: str) -> None:
    """Record aggregate operator types and timings, discarding SQL and plan details."""
    import json
    import math

    session = _active.get()
    if not session or not session[2]:
        return
    profile_tree = json.loads(profile)
    current = session[1].get_current_span()
    pending = list(profile_tree.get("operator", profile_tree.get("children", [])))
    count = 0
    while pending:
        node = pending.pop()
        pending.extend(node.get("children", []))
        kind = str(node.get("operator_type", node.get("type", ""))).strip().upper()
        operator = node.get("operator", {})
        if isinstance(operator, dict):
            kind = str(operator.get("type", kind)).strip().upper()
        else:
            operator = {}
        duration = operator.get("timing", node.get("timing", node.get("operator_timing")))
        if not kind:
            continue
        fields = {"type": kind if kind in _operator_types else "OTHER"}
        rows = node.get("intermediate_rows", node.get("operator_cardinality"))
        if type(rows) is int and rows >= 0:
            fields["rows"] = rows
        if isinstance(duration, (int, float)) and math.isfinite(duration) and duration >= 0:
            fields["duration_ms"] = round(duration * 1000, 6)
        current.add_event("db.operator", fields)
        count += 1
    annotate(operator_count=count, profile_available=bool(count))


@contextmanager
def trace_session(root_name: str):
    """Create an SDK provider and one JSONL file for this traced CLI invocation."""
    import json
    import os
    from pathlib import Path
    import sys

    try:
        from opentelemetry import trace
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter, SpanExportResult
        from opentelemetry.sdk.trace.sampling import ALWAYS_ON

        directory = Path(os.getenv("CLAIMS_TRACE_DIR") or ".work/traces")
        directory.mkdir(parents=True, exist_ok=True)
    except (ImportError, OSError):
        print("Local tracing is unavailable.", file=sys.stderr)
        yield
        return

    class LocalExporter(SpanExporter):
        """Append finished child and parent spans to a single request file."""

        unavailable = False

        def export(self, spans):
            """Write completed spans with their parentage and approved operational measurements."""
            if self.unavailable:
                return SpanExportResult.FAILURE
            for item in spans:
                context = item.get_span_context()
                trace_hex = f"{context.trace_id:032x}"
                record = {
                    "service": "claims-bi",
                    "name": item.name,
                    "trace_id": trace_hex,
                    "kind": item.kind.name,
                    "span_id": f"{context.span_id:016x}",
                    "parent_span_id": f"{item.parent.span_id:016x}" if item.parent else None,
                    "start_unix_ns": item.start_time,
                    "end_unix_ns": item.end_time,
                    "duration_ms": round((item.end_time - item.start_time) / 1e6, 6),
                    "status": item.status.status_code.name,
                    "attributes": dict(item.attributes),
                    "events": [
                        {"name": event.name, "attributes": dict(event.attributes)}
                        for event in item.events
                        if event.name == "db.operator"
                    ],
                }
                try:
                    with (directory / f"{trace_hex}.jsonl").open("a", encoding="utf-8") as target:
                        target.write(json.dumps(record, allow_nan=False) + "\n")
                except OSError:
                    self.unavailable = True
                    print("Local trace export is unavailable.", file=sys.stderr)
                    return SpanExportResult.FAILURE
            return SpanExportResult.SUCCESS

    try:
        provider = TracerProvider(
            resource=Resource({"service.name": "claims-bi"}),
            sampler=ALWAYS_ON,
            shutdown_on_exit=False,
        )
        provider.add_span_processor(SimpleSpanProcessor(LocalExporter()))
    except (OSError, ValueError):
        print("Local tracing is unavailable.", file=sys.stderr)
        yield
        return
    tracer = provider.get_tracer("claims_bi")
    token = _active.set((tracer, trace, os.getenv("CLAIMS_TRACE_OPERATORS") == "1"))
    try:
        with span(root_name):
            yield
    finally:
        _active.reset(token)
        try:
            provider.shutdown()
        except (OSError, ValueError):
            print("Local tracing could not finish.", file=sys.stderr)
