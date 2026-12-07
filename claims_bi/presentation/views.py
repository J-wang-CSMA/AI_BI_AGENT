"""Present the rows of one accepted calculation without interpreting the question."""

from dataclasses import dataclass

from .render import Report
from ..telemetry.tracing import annotate, span


FORMATS = ("auto", "text", "number", "table", "chart", "dashboard")


@dataclass
class Presentation:
    """Describe the delivered view separately from the requested view."""

    requested: str
    format: str
    path: str | None = None
    reason: str | None = None

    def fields(self) -> dict:
        """Return only metadata fields that apply to the delivered result."""
        return {key: value for key, value in vars(self).items() if value is not None}


def present(requested, report: Report, plan, result, as_of, statements, path, display_labels):
    """Choose and optionally export a view without asking another question or reading the database."""
    fallback = "number" if report.scalar else "table" if report.rows else "text"
    view = fallback if requested in (None, "auto") else requested
    metadata = Presentation(requested or "auto", view)
    if not report.rows:
        metadata.format = "text"
    elif view == "number" and not report.scalar:
        metadata.format = "table"
        metadata.reason = (
            "One number would omit reporting groups or measures. The table shows the complete result."
        )
    elif view in ("chart", "dashboard"):
        from .visual_report import chart_limitation, save_report

        keys = [report.columns.index(key) for key in plan.metrics if key in report.columns]
        chart_note = chart_limitation(plan, report)
        if not any(row[i] is not None for row in report.rows for i in keys):
            metadata.format = fallback
            metadata.reason = (
                "The requested measures have no usable values to plot. The answer includes their coverage."
            )
        elif view == "chart" and report.scalar:
            metadata.format = "number"
            metadata.reason = "The result contains a single value. A number preserves the whole result."
        elif view == "chart" and chart_note:
            metadata.format = "table"
            metadata.reason = chart_note
        else:
            try:
                with span("agent.export", view=view):
                    saved = save_report(
                        view, report, plan, result, as_of, statements, display_labels, chart_note
                    )
            except Exception:
                metadata.format = fallback
                metadata.reason = (
                    "The local HTML report could not be saved. The complete result is included here."
                )
                path.append("report export unavailable")
            else:
                metadata.path = str(saved)
                metadata.reason = chart_note
                path.append("save " + view)
    annotate(view=metadata.format)
    text = report.text("auto" if metadata.format in {"chart", "dashboard"} else metadata.format)
    if metadata.reason:
        text += "\n\n" + metadata.reason
    return text, metadata
