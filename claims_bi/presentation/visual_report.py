"""Write a self-contained HTML view from the same evidence returned by the claims CLI."""

from collections import defaultdict
from datetime import date
from html import escape
import os
from pathlib import Path
import tempfile

from ..agent.plan import TIME_DIMENSIONS
from ..sql.analytics import IDENTITY
from .render import display_value, format_value, label


_COLORS = ("#126b64", "#9b572a", "#6265a2", "#317bb0", "#a04863", "#69783a")
_CSS = """
*{box-sizing:border-box}
body{margin:0;background:#f3f5f2;color:#1b332e;font:16px/1.55 Inter,"Segoe UI",sans-serif}
main{max-width:1180px;margin:0 auto;padding:36px clamp(16px,4vw,54px) 60px}
header{border-bottom:2px solid #156960;padding-bottom:18px}
h1,h2,h3,p{margin:0}h1{font-size:clamp(26px,4vw,42px);font-weight:650;line-height:1.15}
h2{font-size:21px;margin-bottom:12px}h3{font-size:17px;margin-bottom:10px}
header p,figcaption,.muted{color:#455853}header p{margin-top:6px}
section,details{margin-top:22px}ul{margin:6px 0;padding-left:24px}
.charts{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,370px),1fr));gap:14px}
figure{margin:0;background:#fff;border:1px solid #cbd6d0;border-radius:8px;padding:18px;min-width:0}
.bars{display:grid;grid-template-columns:minmax(60px,1fr) minmax(40px,1.3fr) auto;
gap:7px 9px;align-items:center;font-size:13px}.bar{display:contents}.bar span{overflow-wrap:anywhere}
.bar b{font-variant-numeric:tabular-nums}
.track{height:16px;width:100%;background:#edf2ef}.line{width:100%;height:auto;overflow:visible}
.legend{display:flex;gap:12px;flex-wrap:wrap;font-size:12px}.legend span{display:flex;gap:5px;align-items:center}
.legend svg{width:10px;height:10px}.cell{font-size:32px;font-weight:650}
.scroll{overflow:auto;max-height:70vh;border:1px solid #cbd6d0;background:white;border-radius:6px}
table{width:100%;border-collapse:separate;border-spacing:0;font-size:14px;font-variant-numeric:tabular-nums}
th,td{padding:8px 12px;text-align:left;white-space:nowrap;border-bottom:1px solid #e4eae6}
th{position:sticky;top:0;background:#e4eee9;color:#25473f;text-align:left}
.num,th.num{text-align:right}summary{cursor:pointer;font-weight:600}pre{background:#fff;border:1px solid #cbd6d0;
padding:12px;max-height:42vh;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere}
@media print{body{background:white}main{max-width:none;padding:0}.scroll,pre{max-height:none;overflow:visible}}
"""


def _text(value) -> str:
    """Escape a result label before embedding it in HTML or SVG."""
    return escape(str(value), quote=True)


def _display(column, value, labels):
    """Add readable dimension labels and the same units used by the text answer."""
    if value is not None and (column == "country" or (column, str(value)) in labels):
        return display_value(column, value, labels)
    return format_value(column, value)


def _table(columns, rows, labels):
    """Keep every returned cell and coverage column in the accessible data table."""
    headers = []
    for index, column in enumerate(columns):
        numeric = ' class="num"' if any(isinstance(row[index], (int, float)) for row in rows) else ""
        headers.append(f'<th scope="col"{numeric}>{_text(label(column))}</th>')
    head = "".join(headers)
    body = []
    for row in rows:
        cells = []
        for key, value in zip(columns, row):
            numeric = ' class="num"' if isinstance(value, (int, float)) else ""
            cells.append(f"<td{numeric}>{_text(_display(key, value, labels))}</td>")
        body.append("<tr>" + "".join(cells) + "</tr>")
    return (
        '<div class="scroll" tabindex="0" aria-label="Result table"><table><thead><tr>'
        + head
        + "</tr></thead><tbody>"
        + "".join(body)
        + "</tbody></table></div>"
    )


def _bars(entries, metric):
    """Plot complete categorical results on a shared axis with a visible zero line."""
    available = [value for _, value in entries if value is not None]
    if not available:
        return '<p class="muted">This measure has no usable values.</p>'
    low, high = min(0, min(available)), max(0, max(available))
    span = high - low or 1
    zero = 100 * (-low / span)
    bars = []
    for name, value in entries:
        mark = ""
        if value is not None:
            end = 100 * ((value - low) / span)
            mark = f'<rect x="{min(zero, end):.3f}" y="2" width="{abs(end - zero):.3f}" height="12" fill="#126b64"/>'
        track = (
            f'<svg class="track" aria-hidden="true" viewBox="0 0 100 16" preserveAspectRatio="none">'
            f'{mark}<path d="M{zero:.3f} 0v16" stroke="#52645f" vector-effect="non-scaling-stroke"/></svg>'
        )
        bars.append(
            f'<div class="bar"><span>{_text(name)}</span>{track}<b>{_text(format_value(metric, value))}</b></div>'
        )
    return '<div class="bars">' + "".join(bars) + "</div>"


def _adjacent(left, right, grain):
    """Identify successive calendar buckets so missing dates never acquire invented values."""
    days = (right - left).days
    if grain == "day":
        return days == 1
    if grain == "week":
        return days == 7
    months = (right.year - left.year) * 12 + right.month - left.month
    return months == {"month": 1, "quarter": 3, "year": 12}[grain]


def _trend(series, metric, grain):
    """Use elapsed calendar days on the x axis. Missing values interrupt a line."""
    dates = sorted({d for points in series.values() for d, _ in points})
    numeric = [value for points in series.values() for _, value in points if value is not None]
    if not numeric:
        return '<p class="muted">This measure has no usable values.</p>'
    lower, upper = min(0, min(numeric)), max(0, max(numeric))
    width, height = 520, 186
    range_days = max(1, (dates[-1] - dates[0]).days)
    left, right, top, bottom = 86, width - 10, 14, height - 35

    def x(day):
        """Scale an observation date to the horizontal axis."""
        return left + (right - left) * ((day - dates[0]).days / range_days)

    def y(value):
        """Scale the measure against the panel's numeric axis."""
        return bottom - (bottom - top) * ((value - lower) / (upper - lower or 1))

    svg = [
        f'<svg class="line" role="img" aria-label="{_text(label(metric))} over time" viewBox="0 0 {width} {height}">'
    ]
    for tick in dict.fromkeys([lower, upper]):
        svg.append(
            f'<path d="M{left} {y(tick):.2f}H{right}" stroke="#cbd6d0"/>'
            f'<text x="{left - 6}" y="{y(tick) + 4:.2f}" text-anchor="end" font-size="11">{_text(format_value(metric, tick))}</text>'
        )
    for d in dict.fromkeys([dates[0], dates[-1]]):
        alignment = "start" if d == dates[0] else "end"
        svg.append(
            f'<text x="{x(d):.2f}" y="{height - 7}" text-anchor="{alignment}" font-size="12">{d.isoformat()}</text>'
        )
    legend = []
    for index, (name, points) in enumerate(sorted(series.items())):
        color = _COLORS[index]
        values = dict(points)
        segments = []
        pen = "M"
        previous = None
        for d in dates:
            if previous and not _adjacent(previous, d, grain):
                pen = "M"
            previous = d
            val = values.get(d)
            if val is None:
                pen = "M"
                continue
            px, py = x(d), y(val)
            segments.append(f"{pen}{px:.2f} {py:.2f}")
            pen = "L"
            tooltip = _text(f"{name} {d.isoformat()} · {format_value(metric, val)}")
            svg.append(
                f'<circle cx="{px:.2f}" cy="{py:.2f}" r="2.6" fill="{color}"><title>{tooltip}</title></circle>'
            )
        svg.append(f'<path d="{" ".join(segments)}" stroke="{color}" fill="none" stroke-width="2"/>')
        if name:
            legend.append(
                f'<span><svg aria-hidden="true"><circle cx="5" cy="5" r="5" fill="{color}"/></svg>{_text(name)}</span>'
            )
    return "".join(svg) + '</svg><div class="legend">' + "".join(legend) + "</div>"


def chart_limitation(plan, report):
    """Decide whether every plotted category can remain legible without dropping a row."""
    dims = _dimensions(plan, report)
    temporal = [key for key in dims if key in TIME_DIMENSIONS]
    if len(temporal) == 1:
        indices = [report.columns.index(dim) for dim in dims if dim != temporal[0]]
        groups = {tuple(row[i] for i in indices) for row in report.rows}
        if len(groups) > len(_COLORS) or len(report.rows) > 180:
            return "The full table preserves all the series and periods at this level of detail."
    elif len(report.rows) > 16:
        return "There are more than 16 reporting groups. The full table preserves every group."
    return None


def _dimensions(plan, report):
    """Include the registry ID of each displayed entity when naming chart series."""
    keys = set(plan.dimensions) | {f"{dim}_id" for dim in plan.dimensions if dim in IDENTITY}
    return [key for key in report.columns if key in keys]


def _figures(plan, report, labels):
    """Draw a separate chart for each requested unit or percentage."""
    dims = _dimensions(plan, report)
    temporal = [key for key in dims if key in TIME_DIMENSIONS]
    keys = [f"share_pct_{key}" for key in plan.metrics] if plan.share else list(plan.metrics)
    if plan.comparison != "none":
        keys = [f"change_{key}" for key in plan.metrics]
    records = [dict(zip(report.columns, row)) for row in report.rows]
    figures = []
    for key in keys:

        def name(row, fields):
            """Identify the row's category or time series without combining its measures."""
            return " · ".join(_display(field, row[field], labels) for field in fields)

        if not dims and len(records) == 1:
            graph = '<div class="cell">' + _text(format_value(key, records[0][key])) + "</div>"
        elif len(temporal) == 1:
            by = [d for d in dims if d != temporal[0]]
            series = defaultdict(list)
            for row in records:
                series[name(row, by)].append((date.fromisoformat(str(row[temporal[0]])), row[key]))
            graph = _trend(series, key, temporal[0])
        else:
            graph = _bars([(name(row, dims), row[key]) for row in records], key)
        figures.append(f"<figure><h3>{_text(label(key))}</h3>{graph}</figure>")
    return '<div class="charts">' + "".join(figures) + "</div>"


def save_report(view, report, plan, result, as_of, statements, labels, chart_note=None):
    """Write a new local HTML file using generated names and the statements already executed."""
    figures = "" if chart_note else _figures(plan, report, labels)
    heading = "Claims dashboard" if view == "dashboard" else "Claims chart"
    coverage = "".join(f"<li>{_text(note)}</li>" for note in report.notes)
    evidence = (
        f"<details><summary>Executed SQL ({len(statements)} statements)</summary>"
        + "".join(f"<pre><code>{_text(sql)}</code></pre>" for sql in statements)
        + "</details>"
    )
    html = (
        f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'\">"
        f"<title>{heading}</title><style>{_CSS}</style></head><body><main>"
        f"<header><h1>{heading}</h1><p>Reference date {as_of.isoformat()}</p></header>"
        f'<section aria-label="Calculation scope"><p>{_text(report.context)}</p></section>'
        + (f'<section aria-label="Measures">{figures}</section>' if figures else "")
        + (f'<p class="muted">{_text(chart_note)}</p>' if chart_note else "")
        + (f"<section><h2>Coverage</h2><ul>{coverage}</ul></section>" if coverage else "")
        + f"<section><h2>Result table</h2>{_table(result['columns'], result['rows'], labels)}</section>"
        + evidence
        + "</main></body></html>"
    )
    directory = Path(os.environ.get("CLAIMS_ARTIFACT_DIR") or "artifacts").resolve()
    directory.mkdir(parents=True, exist_ok=True)
    path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix=f"claims-{view}-", suffix=".html", dir=directory, delete=False
        ) as handle:
            path = Path(handle.name)
            handle.write(html)
    except OSError:
        if path is not None:
            path.unlink(missing_ok=True)
        raise
    return path
