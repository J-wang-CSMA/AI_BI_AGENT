"""Run the standard read-only SQL command inside a local OpenTelemetry trace."""

from claims_bi.config import load_env
from claims_bi.telemetry.tracing import trace_session


def main() -> None:
    """Start one traced SQL request through the standard public gateway."""
    load_env()
    with trace_session("sql.request"):
        from claims_bi.cli.sql import main as run_sql

        run_sql()


if __name__ == "__main__":
    main()
