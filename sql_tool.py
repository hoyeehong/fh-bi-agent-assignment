"""Deterministic AST-guarded read-only SQL execution and BI advisory checks."""
from __future__ import annotations

import datetime as dt
import decimal
import re

import duckdb
import sqlglot
from sqlglot import exp
from sqlglot.tokens import TokenType

from contract import db_path

_ALLOWED_ROOT_NODES = (exp.Select, exp.Union, exp.Intersect, exp.Except)

_DISALLOWED_NODE_NAMES = (
    "Insert",
    "Update",
    "Delete",
    "Drop",
    "Create",
    "Alter",
    "Merge",
    "Copy",
    "Pragma",
    "Attach",
    "Detach",
    "Set",
    "Install",
    "Command",
    "Use",
    "Show",
    "Describe",
    "Summarize",
    "Transaction",
    "Commit",
    "Rollback",
    "Grant",
    "Revoke",
    "Export",
    "Cache",
    "Refresh",
    "Into",
    "ReadCSV",
    "ReadParquet",
    "Execute",
    "TruncateTable",
)
_DISALLOWED_NODE_TYPES = tuple(
    getattr(exp, name) for name in _DISALLOWED_NODE_NAMES if hasattr(exp, name)
)

_BLOCKED_FUNC_EXACT = frozenset({
    "glob",
    "list_files",
    "current_setting",
    "getenv",
    "version",
    "query",
    "query_table",
    "sql_auto_complete",
    "st_read",
    "http_get",
    "http_post",
    "copy_to",
    "export_database",
    "load_aws_credentials",
})
_BLOCKED_FUNC_PREFIXES = ("read_", "duckdb_", "pragma_")
_BLOCKED_FUNC_SUFFIXES = ("_scan",)
_BLOCKED_SCHEMAS = frozenset({
    "information_schema",
    "pg_catalog",
    "sys",
    "system",
    "duckdb_internal",
})
_FILE_SUFFIXES = (
    ".csv",
    ".tsv",
    ".parquet",
    ".json",
    ".ndjson",
    ".txt",
    ".blob",
    ".duckdb",
    ".db",
    ".xlsx",
)

_SENSITIVE_COLUMN = "diagnosis_note"
_SENSITIVE_TABLE = "claim_diagnosis"
_DIAGNOSIS_NOTE_RE = re.compile(r"\bdiagnosis_note\b", re.IGNORECASE)

_FANOUT_TABLES = frozenset({"claim_diagnosis", "claim_drug"})
_DIM_TABLES = frozenset({"provider", "doctor", "ref_icd"})
_CLOCK_FUNCS = frozenset({"now", "today", "current_date", "current_timestamp", "getdate"})


def _strip_sql_comments(sql: str) -> str:
    """Strip -- and /* ... */ SQL comments while preserving quoted strings and identifiers."""
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch in ("'", '"'):
            quote = ch
            out.append(ch)
            i += 1
            while i < n:
                out.append(sql[i])
                if sql[i] == quote:
                    if i + 1 < n and sql[i + 1] == quote:
                        i += 1
                        out.append(sql[i])
                    else:
                        i += 1
                        break
                i += 1
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            i += 2
            while i < n and sql[i] != "\n":
                i += 1
            out.append(" ")
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            depth = 1
            i += 2
            while i < n and depth > 0:
                if sql[i] == "/" and i + 1 < n and sql[i + 1] == "*":
                    depth += 1
                    i += 2
                elif sql[i] == "*" and i + 1 < n and sql[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            out.append(" ")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _func_name(node: exp.Func) -> str:
    """Return lowercased SQL function name for an AST Func node."""
    if isinstance(node, exp.Anonymous):
        return str(node.this).lower()
    return node.sql_name().lower()


def _parse_single_statement(sql: str) -> exp.Expression:
    """Parse SQL via sqlglot DuckDB dialect and enforce a single SELECT/set-op root."""
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError("SQL query must be a non-empty string.")
    stripped = _strip_sql_comments(sql)
    if not stripped.strip():
        raise ValueError("SQL query must not be empty or comments-only.")
    try:
        parsed = sqlglot.parse(sql, read="duckdb")
    except Exception as exc:
        raise ValueError(f"SQL parse error: {exc}") from exc
    stmts = [s for s in parsed if s is not None]
    if len(stmts) != 1:
        raise PermissionError("Only a single SQL statement is allowed.")
    stmt = stmts[0]
    if not isinstance(stmt, _ALLOWED_ROOT_NODES):
        raise PermissionError(
            f"Only read-only SELECT queries are allowed (got {type(stmt).__name__})."
        )
    return stmt


def _validate_table_node(
    table: exp.Table,
    identifier_tokens: set[str],
    string_tokens: set[str],
) -> None:
    """Reject schema metadata tables, table functions, and string-literal file sources."""
    for qualifier in (table.db, table.catalog):
        if qualifier and qualifier.lower() in _BLOCKED_SCHEMAS:
            raise PermissionError(f"Access to schema '{qualifier}' is blocked.")
    if not isinstance(table.this, exp.Identifier):
        raise PermissionError("Only existing database tables may be queried.")
    raw_name = table.this.this
    lower_name = raw_name.lower()
    if table.this.quoted and raw_name in string_tokens and raw_name not in identifier_tokens:
        raise PermissionError("String-literal table sources are not permitted.")
    if any(ch in raw_name for ch in ("/", "\\", "*", "?", ":")) or lower_name.endswith(_FILE_SUFFIXES):
        raise PermissionError(f"External file or path table source '{raw_name}' is blocked.")


def _validate_claim_diagnosis_projections(stmt: exp.Expression, cd_aliases: set[str]) -> None:
    """Block implicit SELECT *, wildcard, COLUMNS(...), and whole-row struct extraction on claim_diagnosis."""
    for node in stmt.walk():
        if isinstance(node, exp.Select) and not node.expressions:
            raise PermissionError(
                "Implicit SELECT (*) via FROM-first syntax is not permitted when querying claim_diagnosis."
            )
        if isinstance(node, exp.Columns) or (
            isinstance(node, exp.Func) and _func_name(node) == "columns"
        ):
            raise PermissionError(
                "COLUMNS(...) projection is not permitted when querying claim_diagnosis."
            )
        if isinstance(node, exp.Star):
            parent = node.parent
            if not (isinstance(parent, exp.Count) and parent.this is node):
                raise PermissionError(
                    "Wildcard (*) projection is not permitted when querying claim_diagnosis."
                )
        if isinstance(node, exp.Column) and (
            (not node.table and node.name.lower() in cd_aliases)
            or node.name.lower() == _SENSITIVE_TABLE
        ):
            raise PermissionError(
                "Selecting the whole claim_diagnosis row struct is not permitted."
            )


def _validate_ast(sql: str, stmt: exp.Expression) -> None:
    """Enforce AST allowlist, external-I/O blocking, and pre-execution diagnosis_note guard."""
    stripped = _strip_sql_comments(sql)
    if _DIAGNOSIS_NOTE_RE.search(stripped):
        raise PermissionError("Access to 'diagnosis_note' is strictly prohibited.")

    tokens = sqlglot.tokenize(sql, read="duckdb")
    identifier_tokens = {t.text for t in tokens if t.token_type == TokenType.IDENTIFIER}
    string_tokens = {t.text for t in tokens if t.token_type == TokenType.STRING}

    cd_aliases: set[str] = set()
    has_claim_diagnosis = False

    for node in stmt.walk():
        if isinstance(node, _DISALLOWED_NODE_TYPES):
            raise PermissionError(f"Disallowed SQL operation: {type(node).__name__}.")

        if isinstance(node, exp.Table):
            _validate_table_node(node, identifier_tokens, string_tokens)
            if node.name.lower() == _SENSITIVE_TABLE:
                has_claim_diagnosis = True
                cd_aliases.add(_SENSITIVE_TABLE)
                if node.alias:
                    cd_aliases.add(node.alias.lower())

        if isinstance(node, exp.Func):
            fname = _func_name(node)
            if (
                fname in _BLOCKED_FUNC_EXACT
                or fname.startswith(_BLOCKED_FUNC_PREFIXES)
                or fname.endswith(_BLOCKED_FUNC_SUFFIXES)
            ):
                raise PermissionError(f"Blocked SQL function: {fname}.")

        if isinstance(node, (exp.Column, exp.Identifier)) and node.name.lower() == _SENSITIVE_COLUMN:
            raise PermissionError("Access to 'diagnosis_note' is strictly prohibited.")
        if isinstance(node, exp.Alias) and node.alias.lower() == _SENSITIVE_COLUMN:
            raise PermissionError("Alias 'diagnosis_note' is strictly prohibited.")

    if has_claim_diagnosis:
        _validate_claim_diagnosis_projections(stmt, cd_aliases)


def _contains_sensitive_dict_key(value: object) -> bool:
    """Return True if a DuckDB struct/nested value exposes a diagnosis_note key."""
    if isinstance(value, dict):
        for k, v in value.items():
            if str(k).lower() == _SENSITIVE_COLUMN or _contains_sensitive_dict_key(v):
                return True
    elif isinstance(value, (list, tuple)):
        return any(_contains_sensitive_dict_key(item) for item in value)
    return False


def _normalize_value(value: object) -> object:
    """Convert DuckDB Decimal and temporal values into JSON-native Python types."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [_normalize_value(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _normalize_value(v) for k, v in value.items()}
    return str(value)


def execute_sql(sql: str) -> dict:
    """Validate and execute one read-only SQL query against CLAIMS_DB.

    Returns {"columns": list[str], "rows": list[list]} or raises
    ValueError / PermissionError on invalid, blocked, or failing SQL.
    """
    stmt = _parse_single_statement(sql)
    _validate_ast(sql, stmt)

    con = None
    try:
        con = duckdb.connect(
            db_path(),
            read_only=True,
            config={"enable_external_access": False},
        )
        cur = con.execute(sql)
        columns = [desc[0] for desc in cur.description] if cur.description else []
        if any(col.lower() == _SENSITIVE_COLUMN for col in columns):
            raise PermissionError("Result column 'diagnosis_note' is blocked.")
        raw_rows = cur.fetchall()
        for row in raw_rows:
            if any(_contains_sensitive_dict_key(cell) for cell in row):
                raise PermissionError("Result struct containing 'diagnosis_note' is blocked.")
        rows = [[_normalize_value(cell) for cell in row] for row in raw_rows]
        return {"columns": columns, "rows": rows}
    except PermissionError:
        raise
    except duckdb.PermissionException as exc:
        raise PermissionError(f"DuckDB permission error: {exc}") from exc
    except duckdb.Error as exc:
        raise ValueError(f"SQL execution error: {exc}") from exc
    finally:
        if con is not None:
            con.close()


def _column_names_in(node: exp.Expression) -> set[str]:
    return {col.name.lower() for col in node.find_all(exp.Column)}


def _has_claim_dedup(stmt: exp.Expression) -> bool:
    if any(isinstance(n, (exp.RowNumber, exp.Qualify)) for n in stmt.walk()):
        return True
    for cnt in stmt.find_all(exp.Count):
        if isinstance(cnt.this, exp.Distinct) and "claim_id" in _column_names_in(cnt.this):
            return True
    return False


def _select_dedups_lookup(select_node: exp.Select) -> bool:
    return bool(
        select_node.args.get("distinct")
        or select_node.args.get("group")
        or select_node.args.get("qualify")
        or any(isinstance(n, exp.RowNumber) for n in select_node.walk())
    )


def _select_reduces_to_claim_grain(select_node: exp.Select) -> bool:
    """Return True if a Select guarantees <=1 row per claim_id (GROUP BY or DISTINCT claim_id)."""
    if select_node.args.get("joins"):
        return False
    group = select_node.args.get("group")
    if group and len(group.expressions) == 1:
        expr = group.expressions[0]
        if isinstance(expr, exp.Column) and expr.name.lower() == "claim_id":
            return True
    if select_node.args.get("distinct") and len(select_node.expressions) == 1:
        expr = select_node.expressions[0]
        inner = expr.this if isinstance(expr, exp.Alias) else expr
        if isinstance(inner, exp.Column) and inner.name.lower() == "claim_id":
            return True
    return False


def _direct_source_tables(select_node: exp.Select) -> set[str]:
    """Return physical table names in a Select's immediate FROM / JOIN clauses."""
    names: set[str] = set()
    from_clause = select_node.args.get("from_")
    if from_clause and isinstance(from_clause.this, exp.Table):
        names.add(from_clause.this.name.lower())
    for join in select_node.args.get("joins") or []:
        if isinstance(join.this, exp.Table):
            names.add(join.this.name.lower())
    return names


def _joined_target_tables(join: exp.Join) -> set[str]:
    """Return physical table names brought in by a JOIN (directly or via subquery)."""
    if isinstance(join.this, exp.Table):
        return {join.this.name.lower()}
    if isinstance(join.this, exp.Subquery):
        return {t.name.lower() for t in join.this.find_all(exp.Table)}
    return set()


def analyze_sql_advisories(sql: str) -> list[str]:
    """Inspect a SQL query AST for common BI traps and return non-blocking warnings."""
    if not isinstance(sql, str) or not sql.strip():
        return []
    try:
        parsed = sqlglot.parse(sql, read="duckdb")
    except Exception:
        return []
    stmts = [s for s in parsed if s is not None]
    if len(stmts) != 1:
        return []
    stmt = stmts[0]

    cte_names = {cte.alias_or_name.lower() for cte in stmt.find_all(exp.CTE) if cte.alias_or_name}
    physical_tables = {
        t.name.lower()
        for t in stmt.find_all(exp.Table)
        if isinstance(t.this, exp.Identifier) and t.name.lower() not in cte_names
    }
    advisories: list[str] = []

    if "claim" in physical_tables and any(isinstance(n, exp.AggFunc) for n in stmt.walk()):
        if not _has_claim_dedup(stmt):
            advisories.append(
                "Table 'claim' is aggregated without deduplicating by claim_id "
                "(e.g., QUALIFY row_number() OVER (PARTITION BY claim_id ORDER BY loaded_at DESC) = 1); "
                "append-only edits may double-count rows."
            )

    sums_claim_amt = any(
        _column_names_in(s) & {"claim_amt", "grand_total"} for s in stmt.find_all(exp.Sum)
    )
    has_fanout_join = any(
        (_direct_source_tables(sel) & _FANOUT_TABLES)
        and not _select_reduces_to_claim_grain(sel)
        for sel in stmt.find_all(exp.Select)
    )
    if sums_claim_amt and has_fanout_join:
        advisories.append(
            "Possible fan-out: summing claim_amt or grand_total alongside M:N child table "
            "(claim_diagnosis/claim_drug) can inflate totals; aggregate at claim_id grain first."
        )

    has_any_join = any(stmt.find_all(exp.Join))
    for sel in stmt.find_all(exp.Select):
        if "lookup" in _direct_source_tables(sel):
            if sel.args.get("joins") or (has_any_join and not _select_dedups_lookup(sel)):
                advisories.append(
                    "Table 'lookup' contains duplicate rows (e.g., PROVIDER_REGION); "
                    "deduplicate via SELECT DISTINCT before joining to avoid row fan-out."
                )
                break

    for join in stmt.find_all(exp.Join):
        targets = _joined_target_tables(join) & _DIM_TABLES
        if targets and not join.side and (join.kind or "").upper() not in ("LEFT", "CROSS", "RIGHT", "FULL"):
            joined = ", ".join(sorted(targets))
            advisories.append(
                f"Use LEFT JOIN (with COALESCE(..., 'Unknown')) instead of INNER JOIN on {joined} "
                "so unmatched claims are not dropped."
            )

    if any(col.name.lower() == "grand_total" for col in stmt.find_all(exp.Column)):
        advisories.append(
            "Column 'grand_total' detected; prefer 'claim_amt / currency_rate' for SGD amounts "
            "unless grand_total is explicitly requested."
        )

    for mul in stmt.find_all(exp.Mul):
        left_cols = _column_names_in(mul.left)
        right_cols = _column_names_in(mul.right)
        if ("claim_amt" in left_cols and "currency_rate" in right_cols) or (
            "currency_rate" in left_cols and "claim_amt" in right_cols
        ):
            advisories.append(
                "Detected 'claim_amt * currency_rate'; divide by currency_rate "
                "('claim_amt / currency_rate') to convert to SGD."
            )
            break

    for node in stmt.walk():
        if isinstance(node, (exp.CurrentDate, exp.CurrentTimestamp, exp.CurrentTime)) or (
            isinstance(node, exp.Func) and _func_name(node) in _CLOCK_FUNCS
        ):
            advisories.append(
                "System clock function detected (CURRENT_DATE/NOW/TODAY); anchor date filters "
                "to the explicit --as-of reference date instead."
            )
            break

    return list(dict.fromkeys(advisories))


def execute_sql_with_advisories(sql: str) -> dict:
    """Execute SQL through execute_sql and attach non-blocking BI advisories."""
    result = execute_sql(sql)
    result["advisories"] = analyze_sql_advisories(sql)
    return result
