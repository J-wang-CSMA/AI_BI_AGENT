"""Capture timings, measurements and ordered SQL for one request."""

from dataclasses import dataclass, field
import os
from time import perf_counter
from typing import Protocol

from ..telemetry.tracing import annotate
from ..telemetry.meter import PRICES


class AccessDecision(Protocol):
    """Expose the two policy facts used to redact a local receipt."""

    sensitive: bool
    reason: str | None


@dataclass
class Run:
    """Collect only the information needed to audit one answer."""

    started: float
    path: list[str] = field(default_factory=lambda: ["receive question"])
    model: str | None = None
    route: str = "local"
    model_calls: int = 0
    cost_nusd: int = 0
    pending_model_attempts: int = 0
    cache_write: int = 0
    usage: list[int] = field(default_factory=lambda: [0, 0, 0])
    statements: list[str] = field(default_factory=list)
    display_labels: dict[tuple[str, str], str] = field(default_factory=dict)
    requested_format: str | None = None
    delivered_format: str = "text"
    plan: dict | None = None
    compiled_plan: dict | None = None
    scoped_projection: dict | None = None
    analytical_stages: list[dict] = field(default_factory=list)
    log_directory: str | None = None
    privacy_question: str | None = field(default=None, repr=False)
    privacy_decision: AccessDecision | None = None

    def capture_details(self) -> bool:
        """Include intermediate plans when the evaluation runner requests them."""
        return (bool(self.log_directory) or os.getenv("CLAIMS_CAPTURE_PLAN") == "1") and not (
            self.privacy_decision and self.privacy_decision.sensitive
        )

    def record_query(self, result: dict, submitted_sql: str) -> None:
        """Retain the SQL sent to DuckDB, even if fetching or formatting later fails."""
        executed = result.get("executed_sql") or (submitted_sql if result.get("ok") else None)
        if executed:
            self.statements.append(executed)

    def record_analysis(self, stage: str, **fields) -> None:
        """Keep validated analytical arguments and plans only for an authorized local capture."""
        if self.capture_details():
            self.analytical_stages.append({"stage": stage, **fields})

    def finish(
        self,
        outcome: str,
        answer: str,
        result: dict | None = None,
        statement: str | None = None,
        presentation: dict | None = None,
    ) -> dict:
        """Emit the same observable contract for answers and abstentions."""
        result = result or {}
        if outcome != "answered":
            self.delivered_format = "text"
        self.path.append("return " + self.delivered_format)
        cost_status = "pending" if self.pending_model_attempts else "settled"
        if self.model_calls and self.model not in PRICES:
            cost_status = "unpriced"
        annotate(outcome=outcome, route=self.route, rows=len(result.get("rows", [])),
                 view=self.delivered_format, cost_status=cost_status)
        if presentation is None and self.requested_format and outcome != "answered":
            presentation = {"requested": self.requested_format, "format": "text"}
        include_details = outcome not in {"error", "restricted"} and self.route != "privacy" and self.capture_details()
        return {
            "answer": answer,
            "sql": self.statements + ([statement] if statement else []),
            "outcome": outcome,
            "columns": result.get("columns", []),
            "rows": result.get("rows", []),
            "model": self.model,
            "path": self.path,
            "elapsed_ms": round((perf_counter() - self.started) * 1000, 2),
            "route": self.route,
            "model_calls": self.model_calls,
            "transport_retries": 0,
            "tokens": {
                **dict(zip(("input", "cached_input", "output"), self.usage)),
                "cache_write": self.cache_write,
            },
            "cost_usd": None if cost_status == "unpriced" else self.cost_nusd / 1_000_000_000,
            "cost_status": cost_status,
            **({"presentation": presentation} if presentation else {}),
            **(
                {"plan": self.plan, "compiled_plan": self.compiled_plan}
                if self.plan and include_details
                else {}
            ),
            **(
                {"compiled_plan": self.scoped_projection}
                if outcome == "answered"
                and self.scoped_projection is not None
                and os.getenv("CLAIMS_CAPTURE_PLAN") == "1"
                else {}
            ),
            **(
                {"analytical_stages": self.analytical_stages}
                if self.analytical_stages and include_details
                else {}
            ),
        }
