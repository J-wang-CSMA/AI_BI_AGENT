"""Run bounded analytical queries against the configured claims database."""

from __future__ import annotations

import math
import os
from datetime import date, time, timedelta
from decimal import Decimal
from threading import Timer

import duckdb
import sqlglot
from sqlglot import ErrorLevel, exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.scope import traverse_scope

from ..config import ConfigurationError, load_env, positive_setting, result_limit
from ..telemetry.tracing import annotate, operators_enabled, record_operators, span


PUBLIC_COLUMNS = {
    "claim": ("claim_id", "provider_id", "doctor_id", "visit_date", "approved_on", "rejected_on",
              "voided_on", "currency_code", "currency_rate", "claim_amt", "grand_total", "visit_type", "loaded_at"),
    "claim_diagnosis": ("claim_id", "icd_id"),
    "claim_drug": ("claim_id", "drug_id", "qty", "cost"),
    "doctor": ("doctor_id", "name", "specialty"),
    "drug": ("drug_id", "name", "type"),
    "lookup": ("type", "value", "descr"),
    "provider": ("provider_id", "name", "type", "country_code", "region"),
    "ref_icd": ("icd_id", "icd_code", "descr"),
}
PUBLIC_TABLES = frozenset(PUBLIC_COLUMNS)
MAX_ROWS = 1_000
MAX_COLUMNS = 128
MAX_SQL_LENGTH = 32_000
MAX_NODES = 4_000
QUERY_SECONDS = 60

ALLOWED_NODES = frozenset(
    """
    select with cte subquery union intersect except from table tablealias join
    where group having qualify order ordered limit offset distinct values tuple
    column identifier star alias literal boolean null paren var
    add sub mul div intdiv mod neg eq neq nullsafeeq gt gte lt lte between in is not
    and or exists like ilike case if coalesce nullif greatest least
    cast trycast datatype datatypeparam interval extract
    sum avg count countif min max first last anyvalue median stddev variance
    round floor ceil abs sign lower upper trim length regexplike splitpart replace left right dpipe
    year quarter month week day lastday datediff datetrunc timestamptrunc timetostr
    rownumber rank denserank lag lead window windowspec filter
    anonymous
    """.split()
)
ALLOWED_NAMED_FUNCTIONS = frozenset({"date_part", "isfinite"})
ALLOWED_CAST_TYPES = frozenset(
    """
    BOOLEAN TINYINT SMALLINT INT BIGINT INT128 UTINYINT USMALLINT UINT UBIGINT
    DECIMAL FLOAT DOUBLE VARCHAR CHAR TEXT DATE TIME TIMESTAMP TIMESTAMPTZ INTERVAL
    """.split()
)


class QueryPolicyError(ValueError):
    """Describe a query that cannot run within the claims analytics policy."""


def _check_sources(query: exp.Expression) -> None:
    """Resolve table names in their CTE scopes and check wildcard projections."""
    normalized = normalize_identifiers(query.copy(), dialect="duckdb")
    resolved_tables = set()
    for scope in traverse_scope(normalized):
        for table in scope.tables:
            resolved_tables.add(id(table))
            if table.name not in PUBLIC_TABLES and table.name not in scope.cte_sources:
                raise QueryPolicyError("Only the claims tables are available.")

        sensitive_aliases = set()
        for alias, (_, source) in scope.selected_sources.items():
            if isinstance(source, exp.Table):
                if source.name.casefold() not in PUBLIC_TABLES:
                    raise QueryPolicyError("Only the claims tables are available.")
                if source.name.casefold() == "claim_diagnosis":
                    sensitive_aliases.add(alias.casefold())

        if not sensitive_aliases:
            continue
        for projection in scope.expression.selects:
            if isinstance(projection, exp.Star) or (
                isinstance(projection, exp.Column)
                and projection.is_star
                and projection.table.casefold() in sensitive_aliases
            ):
                raise QueryPolicyError(
                    "Select the diagnosis keys explicitly. Diagnosis notes are private."
                )
        for column in scope.columns:
            if not column.table and column.name.casefold() in sensitive_aliases:
                raise QueryPolicyError(
                    "Select the diagnosis keys explicitly. Diagnosis notes are private."
                )
    if any(id(table) not in resolved_tables for table in normalized.find_all(exp.Table)):
        raise QueryPolicyError("Every table reference must belong to a claims query.")


def _approved_sql(sql: str) -> str:
    """Parse one analytical statement and emit the validated DuckDB syntax."""
    maximum_length = positive_setting("CLAIMS_MAX_SQL_CHARS", MAX_SQL_LENGTH, 250000)
    maximum_nodes = positive_setting("CLAIMS_MAX_SQL_NODES", MAX_NODES, 30000)
    if not isinstance(sql, str) or not sql.strip() or len(sql) > maximum_length:
        raise QueryPolicyError(f"Submit one analytical query of at most {maximum_length:,} characters.")
    statements = sqlglot.parse(sql, read="duckdb")
    if len(statements) != 1 or not isinstance(statements[0], (exp.Select, exp.SetOperation)):
        raise QueryPolicyError("Only a single read-only SELECT statement is allowed.")

    query = statements[0]
    for index, node in enumerate(query.walk(), start=1):
        if index > maximum_nodes:
            raise QueryPolicyError("The query is too complex. Reduce the number of expressions.")
        if node.key not in ALLOWED_NODES:
            raise QueryPolicyError("The query uses an operation outside the claims analytics policy.")
        if isinstance(node, exp.Identifier) and node.name.casefold() == "diagnosis_note":
            raise QueryPolicyError("Diagnosis notes are private.")
        if isinstance(node, exp.Table) and (
            not isinstance(node.this, exp.Identifier) or node.db or node.catalog
        ):
            raise QueryPolicyError("Use an unqualified claims table or a common table expression.")
        if isinstance(node, exp.Column) and (node.db or node.catalog):
            raise QueryPolicyError("Use a column name or its table alias.")
        if isinstance(node, exp.Anonymous) and node.name.casefold() not in ALLOWED_NAMED_FUNCTIONS:
            raise QueryPolicyError("The function is outside the claims analytics policy.")
        if isinstance(node, exp.DataType) and node.this.name not in ALLOWED_CAST_TYPES:
            raise QueryPolicyError("The requested data type is outside the claims analytics policy.")
        if isinstance(node, exp.With) and node.args.get("recursive"):
            raise QueryPolicyError("Recursive queries are outside the claims analytics policy.")
        if isinstance(node, exp.Star) and any(node.args.values()):
            raise QueryPolicyError("Use explicit column names for a modified wildcard.")
    _check_sources(query)
    return query.sql(dialect="duckdb", comments=False, unsupported_level=ErrorLevel.RAISE)


def _json_value(value: object) -> object:
    """Convert DuckDB scalar results to interoperable JSON values."""
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise QueryPolicyError("The query produced a non-finite numeric result.")
        if value == value.to_integral_value():
            return int(value)
        number = float(value)
        if Decimal(str(number)) != value:
            raise QueryPolicyError("A numeric result exceeds JSON precision. Round it to fewer places.")
        return number
    if isinstance(value, float) and not math.isfinite(value):
        raise QueryPolicyError("The query produced a non-finite numeric result.")
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return str(value)
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    if value is None or isinstance(value, (str, int, float)):
        return value
    raise QueryPolicyError("The result contains a value that cannot be represented in JSON.")


def execute(sql: str) -> dict:
    """Execute approved SQL and return its actual text, columns, and JSON rows."""
    submitted_sql = None
    try:
        load_env()
        max_rows = result_limit(MAX_ROWS)
        max_columns = positive_setting("CLAIMS_MAX_COLUMNS", MAX_COLUMNS, 1024)
        seconds = positive_setting("CLAIMS_SQL_TIMEOUT_SECONDS", QUERY_SECONDS, 1800)
        with span("db.policy"):
            statement = _approved_sql(sql)
        database_path = os.environ.get("CLAIMS_DB")
        if not database_path:
            raise QueryPolicyError("Set CLAIMS_DB to the claims DuckDB file.")

        settings = {
            "enable_external_access": "false",
            "python_enable_replacements": "false",
            "threads": "2",
            "memory_limit": f'{positive_setting("CLAIMS_SQL_MEMORY_MIB", 256, 8192)}MiB',
            "max_temp_directory_size": "0B",
        }
        with span("db.connect"):
            connection = duckdb.connect(database_path, read_only=True, config=settings)
        with connection:
            with span("db.prepare"):
                catalog = connection.execute("SELECT current_database()").fetchone()[0]
                catalog_identifier = '"' + catalog.replace('"', '""') + '"'
                columns = connection.execute(
                    "SELECT table_name, column_name FROM information_schema.columns "
                    "WHERE table_catalog = ? AND table_schema = 'main'", [catalog]
                ).fetchall()
                available = {}
                for table, column in columns:
                    available.setdefault(table, set()).add(column)
                for table, permitted in PUBLIC_COLUMNS.items():
                    if table not in available or available[table] == set(permitted):
                        continue
                    projection = ", ".join(name for name in permitted if name in available[table])
                    if not projection:
                        raise QueryPolicyError("A claims table has no permitted columns.")
                    connection.execute(f"CREATE TEMP VIEW {table} AS SELECT {projection} "
                                       f"FROM {catalog_identifier}.main.{table}")
                profile_query = operators_enabled()
                if profile_query:
                    connection.execute("SET enable_profiling = 'no_output'")
            deadline = Timer(seconds, connection.interrupt)
            deadline.start()
            try:
                submitted_sql = statement
                with span("db.execute"):
                    result = connection.execute(statement)
                    columns = [description[0] for description in result.description]
                    if len(columns) > max_columns:
                        raise QueryPolicyError(f"Select at most {max_columns} result columns.")
                    with span("db.fetch"):
                        rows = result.fetchmany(max_rows + 1)
                        annotate(columns=len(columns), rows=len(rows))
                    if profile_query:
                        try:
                            record_operators(connection.get_profiling_information())
                        except (duckdb.Error, ValueError):
                            annotate(profile_available=False)
            finally:
                deadline.cancel()
                deadline.join()

        if len(rows) > max_rows:
            raise QueryPolicyError(f"The result exceeds {max_rows:,} rows. Use a LIMIT or increase CLAIMS_MAX_ROWS.")
        with span("db.serialize"):
            return {
                "ok": True,
                "columns": columns,
                "rows": [[_json_value(value) for value in row] for row in rows],
                "executed_sql": statement,
            }
    except (ConfigurationError, QueryPolicyError) as error:
        message = str(error)
    except (SqlglotError, RecursionError):
        message = "The SQL could not be parsed as a supported DuckDB query."
    except duckdb.InterruptException:
        message = "The query exceeded the execution time limit."
    except duckdb.IOException:
        message = "Could not open or read the configured claims database."
    except duckdb.Error:
        message = "DuckDB could not run the query. Check its columns and data types."
    failure = {"ok": False, "error": message}
    if submitted_sql is not None:
        failure["executed_sql"] = submitted_sql
    return failure
