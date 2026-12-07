"""Account for hosted benchmark calls using transactional, cross-process reservations."""

import json
import os
import sqlite3
import time
from contextlib import closing
from decimal import Decimal
from pathlib import Path

MODEL = "gpt-5.4-mini-2026-03-17"
MAX_OUTPUT = 850
FULL_MODEL = "gpt-5.4-2026-03-05"
GROUNDED_CAP = Decimal("73.872076225")
PRICES = {
    MODEL: (750, 75, 750, 4500),
    FULL_MODEL: (2500, 250, 2500, 15000),
    "gpt-6-luna": (100, 10, 125, 500),
}
CAMPAIGN_LIMITS = {
    "incumbent/development": 8,
    "incumbent/selection": 5,
    "incumbent/release": 6,
    "incumbent/reserve": 6,
    "formal/development": 6,
    "formal/selection": 5,
    "formal/release": 6,
    "formal/verification": Decimal("5.17"),
    "grounded/selection": 7,
    "grounded/release": 13,
    "grounded/second-selection": 10,
    "grounded/reserve": 13,
    "grounded/high-effort": GROUNDED_CAP,
}


def usage_counts(usage) -> tuple[int, int, int]:
    """Return prompt, cached-prompt and completion tokens recorded by the provider."""
    if hasattr(usage, "input_tokens"):
        return (
            usage.input_tokens,
            getattr(usage.input_tokens_details, "cached_tokens", 0) or 0,
            usage.output_tokens,
        )
    cached = getattr(getattr(usage, "prompt_tokens_details", None), "cached_tokens", 0)
    return usage.prompt_tokens, cached or 0, usage.completion_tokens


def cache_writes(usage) -> int:
    """Cache writes are a subset of the provider's total prompt tokens."""
    details = getattr(usage, "input_tokens_details", None) or getattr(
        usage, "prompt_tokens_details", None
    )
    return getattr(details, "cache_write_tokens", 0) or 0


def charge(tokens: tuple[int, int, int], model: str = MODEL, writes: int = 0) -> int:
    """Price each input token once at its uncached, cache-read or cache-write rate."""
    prompt, cached, completion = tokens
    regular, read, write, output = PRICES[model]
    return (
        (prompt - cached - writes) * regular
        + cached * read
        + writes * write
        + completion * output
    )


def reserve(model: str, request: dict) -> tuple[str, int, str] | None:
    """Reserve an upper bound before dispatch. Unreported usage retains that reservation."""
    phase = os.getenv("CLAIMS_EVAL_PHASE", "manual")
    path = os.getenv("CLAIMS_BUDGET_DB")
    if not path:
        if phase.startswith("grounded/"):
            raise ValueError("A paid study requires the existing shared ledger.")
        return None
    if model not in PRICES:
        raise RuntimeError(
            "The evaluation ledger has no verified price for this model."
        )
    phase_limit = CAMPAIGN_LIMITS.get(phase)
    project_limit = Decimal(50 if phase_limit is not None else 25)
    if phase.startswith("grounded/"):
        project_limit = GROUNDED_CAP
    cap = min(
        project_limit, Decimal(os.getenv("CLAIMS_BUDGET_LIMIT_USD", str(project_limit)))
    )
    if phase.startswith(("incumbent/", "formal/", "grounded/")) and phase_limit is None:
        raise ValueError("Unknown evaluation phase.")
    if phase.startswith("formal/"):
        cap = min(cap, Decimal("48.872076225"))
    if phase_limit is not None and not Path(path).is_file():
        raise ValueError("Use the existing project ledger for this campaign.")
    size = len(json.dumps(request, ensure_ascii=False).encode("utf-8")) + 2048
    if phase.startswith("grounded/") and size > 260000:
        raise ValueError("The planner request exceeds the priced short-context allowance.")
    maximum_input = max(PRICES[model][:3])
    maximum_output = request.get(
        "max_output_tokens", request.get("max_completion_tokens", MAX_OUTPUT)
    )
    maximum = size * maximum_input + maximum_output * PRICES[model][3]
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=30)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS calls "
            "(id INTEGER PRIMARY KEY, phase TEXT, time REAL, cost INTEGER, settled INTEGER, "
            "input INTEGER, cached INTEGER, output INTEGER)"
        )
        db.execute("BEGIN IMMEDIATE")
        columns = {line[1] for line in db.execute("PRAGMA table_info(calls)")}
        if "model" not in columns:
            db.execute("ALTER TABLE calls ADD COLUMN model TEXT")
        if "cache_write" not in columns:
            db.execute("ALTER TABLE calls ADD COLUMN cache_write INTEGER")
        used = db.execute("SELECT COALESCE(SUM(cost), 0) FROM calls").fetchone()[0]
        if phase_limit is not None:
            phase_used = db.execute(
                "SELECT COALESCE(SUM(cost), 0) FROM calls WHERE phase = ?", (phase,)
            ).fetchone()[0]
            if phase_used + maximum > phase_limit * 1_000_000_000:
                raise RuntimeError(
                    "The hosted evaluation phase has reached its spending limit."
                )
            if phase == "grounded/high-effort":
                used = phase_used
        if used + maximum > int(cap * 1_000_000_000):
            raise RuntimeError(
                "The hosted evaluation budget has reached its spending limit."
            )
        cursor = db.execute(
            "INSERT INTO calls(phase,time,cost,settled,model) VALUES(?,?,?,0,?)",
            (phase, time.time(), maximum, model),
        )
        return path, cursor.lastrowid, model


def settle(ticket, usage) -> None:
    """Replace the reservation with reported token charges after a completed call."""
    if ticket is None or usage is None:
        return
    path, call_id, model = ticket
    tokens = usage_counts(usage)
    with closing(sqlite3.connect(path, timeout=30)) as db, db:
        db.execute(
            "UPDATE calls SET cost=?,settled=1,input=?,cached=?,output=?,cache_write=? WHERE id=?",
            (
                charge(tokens, model, cache_writes(usage)),
                *tokens,
                cache_writes(usage),
                call_id,
            ),
        )
