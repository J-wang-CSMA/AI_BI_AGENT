"""Expose the shared executor as a one-request JSON command."""

import argparse
import json

from ..sql.database import execute
from ..telemetry.tracing import annotate


def main() -> None:
    """Run the submitted SQL and print one result object."""
    parser = argparse.ArgumentParser(description="Run a read-only claims query.")
    parser.add_argument("--sql", required=True, help="A single DuckDB SELECT statement")
    result = execute(parser.parse_args().sql)
    annotate(outcome="ok" if result["ok"] else "error")
    result.pop("executed_sql", None)
    print(json.dumps(result, ensure_ascii=True, allow_nan=False))
