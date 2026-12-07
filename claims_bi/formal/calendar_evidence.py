"""Verify quantities and calendar coordinates inside an already identified time citation."""

import re
from calendar import month_abbr, month_name
from datetime import date

MONTHS = {
    label.casefold(): index for index in range(1, 13) for label in (month_name[index], month_abbr[index])
}
MONTHS["sept"] = 9
CARDINALS = dict(
    zip(
        [
            "zero",
            "one",
            "two",
            "three",
            "four",
            "five",
            "six",
            "seven",
            "eight",
            "nine",
            "ten",
            "eleven",
            "twelve",
            "thirteen",
            "fourteen",
            "fifteen",
            "sixteen",
            "seventeen",
            "eighteen",
            "nineteen",
        ],
        range(20),
    )
)
CARDINALS.update(
    {
        name: n * 10
        for n, name in enumerate(
            ("twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"), 2
        )
    }
)
UNITS = {
    **{term: unit for unit in ("day", "week", "month", "quarter", "year") for term in (unit, unit + "s")},
    "daily": "day",
    "weekly": "week",
    "monthly": "month",
    "quarterly": "quarter",
    "annual": "year",
    "qtr": "quarter",
    "qtrs": "quarter",
    "yr": "year",
    "yrs": "year",
    "ytd": "year",
    "qtd": "quarter",
    "mtd": "month",
    "wtd": "week",
}
ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4}


def tokens(quote: str) -> list[str]:
    """Tokenize English calendar notation without inferring the meaning of the business request."""
    return re.findall(r"[a-z]+|[0-9]+", quote.casefold())


def quantity(word: str) -> int | None:
    """Read one cardinal number from a cited calendar or ranking expression."""
    return int(word) if word.isascii() and word.isdigit() else CARDINALS.get(word)


def completed_unit(quote: str) -> str | None:
    """Identify an explicitly preceding calendar unit within a submitted time citation."""
    parts = tokens(quote)
    if not {"last", "previous", "preceding", "prior"}.intersection(parts):
        return None
    if any(p in MONTHS or len(p) == 4 and p.isdigit() for p in parts):
        return None
    units = {UNITS[p] for p in parts if p in UNITS}
    if len(units) == 1 and not units.intersection({"day"}):
        return next(iter(units))
    return None


def check_relative(quote: str, unit: str, count: int) -> str | None:
    """Check an explicit unit or quantity without deriving an unstated period from the question."""
    parts = tokens(quote)
    mentioned = {UNITS[p] for p in parts if p in UNITS}
    if mentioned and unit not in mentioned:
        return "The cited calendar unit differs from the selected unit."
    quantities = set()
    for i, word in enumerate(parts):
        if UNITS.get(word) != unit:
            continue
        prior = i - 1
        while prior >= 0 and parts[prior] in {
            "complete",
            "completed",
            "full",
            "calendar",
            "closed",
            "consecutive",
        }:
            prior -= 1
        if prior >= 0 and (value := quantity(parts[prior])) is not None:
            if prior and value < 10 and (tens := CARDINALS.get(parts[prior - 1], 0)) >= 20:
                value += tens
            quantities.add(value)
    if quantities and count not in quantities:
        return "The selected count differs from the number of calendar units in its citation."
    singular = any(p == unit for p in parts)
    if not quantities and singular and completed_unit(quote) and count != 1:
        return "A single preceding calendar unit has count one."
    return None


def check_named(quote: str, year: int, month: int | None, quarter: int | None) -> str | None:
    """Validate named months, numbered quarters and ISO calendar coordinates against their source."""
    parts = tokens(quote)
    if str(year) not in parts:
        return "A named calendar window needs its year in the citation. A count of prior units uses a relative window."
    months = {MONTHS[p] for p in parts if p in MONTHS}
    numeric_months = re.findall(r"(?<!\d)(\d{4})[-/](\d{1,2})(?!\d)", quote)
    months.update(int(m) for y, m in numeric_months if int(y) == year)
    quarters = {int(q) for q in re.findall(r"\bq(?:uarter)?\s*([1-4])\b", quote, flags=re.IGNORECASE)}
    quarters.update(
        ORDINALS[p] for i, p in enumerate(parts[:-1]) if p in ORDINALS and parts[i + 1] == "quarter"
    )
    if months and (month not in months or quarter is not None):
        return "The window must retain the named month in its citation."
    if quarters and (quarter not in quarters or month is not None):
        return "The window must retain the named quarter in its citation."
    if month is not None and not months or quarter is not None and not quarters:
        return "A month or quarter needs supporting calendar coordinates in the cited window."
    return None


def written_dates(quote: str) -> list[date]:
    """Read independently specified ISO or written English dates in the order they appear."""
    marks = []
    for hit in re.finditer(r"\b(\d{4})-(\d{2})-(\d{2})\b", quote):
        marks.append((hit.start(), date(*map(int, hit.groups()))))
    month = "|".join(MONTHS)
    day = r"(\d{1,2})(?:st|nd|rd|th)?"
    for pattern, order in [
        (rf"\b{day}\s+(?:of\s+)?({month})[,.]?\s+(\d{{4}})\b", (2, 1, 0)),
        (rf"\b({month})\.?\s+{day}[,]?\s+(\d{{4}})\b", (2, 0, 1)),
    ]:
        for hit in re.finditer(pattern, quote, re.IGNORECASE):
            groups = hit.groups()
            y, m, d = order
            marks.append((hit.start(), date(int(groups[y]), MONTHS[groups[m].casefold()], int(groups[d]))))
    return [d for _, d in sorted(marks)]
