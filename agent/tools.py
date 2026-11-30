"""Curated 4-tool registry and stateful turn toolbox for the Claims BI agent."""
from __future__ import annotations

import datetime as dt
import decimal
import os
from pathlib import Path
from typing import Any

import duckdb

from contract import db_path as default_db_path, trace
from sql_tool import execute_sql_with_advisories

VALID_TOPICS: tuple[str, ...] = (
    "joins_and_lookups",
    "entities_and_fanout",
    "dates_and_status",
    "ambiguity_and_safety",
)

VALID_STATUSES: tuple[str, ...] = (
    "answered",
    "clarify",
    "declined",
    "unanswerable",
)

_RESTRICTED_COLUMN = "diagnosis_note"
_RESTRICTED_NOTE = "RESTRICTED — sensitive free text; NEVER select or reference in SQL"
_HEAD_ROWS = 25
_TAIL_ROWS = 5
_PREVIEW_LIMIT = _HEAD_ROWS + _TAIL_ROWS
_SAMPLE_LIMIT = 8
_DEFAULT_RULES_DIR = Path(__file__).resolve().parent.parent / "rules"


def _json_safe(val: Any) -> Any:
    if isinstance(val, decimal.Decimal):
        return float(val)
    if isinstance(val, (dt.date, dt.datetime, dt.time)):
        return val.isoformat()
    if isinstance(val, (str, int, float, bool)) or val is None:
        return val
    return str(val)


def _trim_rows(rows: list[list[Any]]) -> tuple[list[list[Any]], bool]:
    total = len(rows)
    if total <= _PREVIEW_LIMIT:
        return rows, False
    omitted = total - _PREVIEW_LIMIT
    marker = [f"... omitted {omitted} of {total} rows ..."]
    return rows[:_HEAD_ROWS] + [marker] + rows[-_TAIL_ROWS:], True


class AgentToolbox:
    """Turn-local tool registry exposing inspect_schema, read_rule, run_sql, and final_answer."""

    def __init__(self, db_path: str | None = None, rules_dir: Path | None = None) -> None:
        self._db_path = db_path
        self._rules_dir = Path(rules_dir) if rules_dir is not None else _DEFAULT_RULES_DIR
        self._query_store: dict[str, dict[str, Any]] = {}
        self._query_seq: int = 0
        self._final_payload: dict[str, Any] | None = None

    @property
    def final_payload(self) -> dict[str, Any] | None:
        """Terminal contract payload populated once a valid final_answer call succeeds."""
        return self._final_payload

    def _resolved_db_path(self) -> str:
        return self._db_path if self._db_path is not None else default_db_path()

    def tool_declarations(self) -> list[dict[str, Any]]:
        """Return clean JSON-schema-style function declarations for Gemini."""
        return [
            {
                "name": "inspect_schema",
                "description": (
                    "Inspect the read-only DuckDB schema. Omit 'table' to list all tables, "
                    "row counts, and distinct lookup codes; pass 'table' to get column types "
                    "and non-sensitive sample values for a specific table."
                ),
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "table": {
                            "type": "STRING",
                            "description": "Optional table name to describe in detail.",
                        },
                    },
                    "required": [],
                },
            },
            {
                "name": "read_rule",
                "description": (
                    "Load an on-demand BI playbook by topic. Valid topics: "
                    "joins_and_lookups, entities_and_fanout, dates_and_status, ambiguity_and_safety."
                ),
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "topic": {
                            "type": "STRING",
                            "description": "Playbook topic name from rules_index.md.",
                        },
                    },
                    "required": ["topic"],
                },
            },
            {
                "name": "run_sql",
                "description": (
                    "Execute a single read-only DuckDB SELECT or WITH query. Returns a query_id, "
                    "columns, trimmed preview rows, total_rows, and non-blocking BI advisories. "
                    "Full results are cached server-side by query_id for final_answer."
                ),
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "sql": {
                            "type": "STRING",
                            "description": "Single read-only DuckDB SELECT or WITH SQL statement.",
                        },
                    },
                    "required": ["sql"],
                },
            },
            {
                "name": "final_answer",
                "description": (
                    "Submit the terminal response and end the turn. Cite run_sql query_ids when "
                    "status is 'answered' so full tables and SQL are attached to the output; "
                    "under 'clarify' or 'unanswerable', diagnostic query_ids attach SQL only "
                    "(tables are kept empty); 'declined' must omit query_ids."
                ),
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "status": {
                            "type": "STRING",
                            "description": "One of: answered, clarify, declined, unanswerable.",
                        },
                        "answer": {
                            "type": "STRING",
                            "description": "Clear, concise natural-language answer or explanation.",
                        },
                        "query_ids": {
                            "type": "ARRAY",
                            "items": {"type": "STRING"},
                            "description": "List of query_id strings from run_sql supporting the answer.",
                        },
                        "assumptions": {
                            "type": "ARRAY",
                            "items": {"type": "STRING"},
                            "description": "Key assumptions, definitions, or caveats applied.",
                        },
                    },
                    "required": ["status", "answer"],
                },
            },
        ]

    def inspect_schema(self, table: str | None = None) -> dict[str, Any]:
        """Inspect all tables + lookup codes, or describe one table without exposing diagnosis_note."""
        con = None
        try:
            con = duckdb.connect(
                self._resolved_db_path(),
                read_only=True,
                config={"enable_external_access": False},
            )
            existing_tables = [row[0] for row in con.execute("SHOW TABLES").fetchall()]
            if table is None:
                tables_info = []
                for tbl in existing_tables:
                    cnt = con.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0]
                    tables_info.append({"name": tbl, "row_count": int(cnt)})
                lookup_rows = []
                if any(t.lower() == "lookup" for t in existing_tables):
                    raw_lookup = con.execute(
                        "SELECT DISTINCT type, value, descr FROM lookup ORDER BY type, value"
                    ).fetchall()
                    lookup_rows = [
                        {"type": _json_safe(t), "value": _json_safe(v), "descr": _json_safe(d)}
                        for t, v, d in raw_lookup
                    ]
                return {
                    "ok": True,
                    "tables": tables_info,
                    "lookup_distinct": lookup_rows,
                }

            if not isinstance(table, str):
                return {"ok": False, "error": "'table' must be a string or null."}

            canonical = next((t for t in existing_tables if t.lower() == table.strip().lower()), None)
            if canonical is None:
                return {
                    "ok": False,
                    "error": f"Unknown table {table!r}. Available tables: {sorted(existing_tables)}",
                }

            row_count = int(con.execute(f'SELECT COUNT(*) FROM "{canonical}"').fetchone()[0])
            desc_rows = con.execute(f'DESCRIBE "{canonical}"').fetchall()
            columns_info: list[dict[str, Any]] = []
            for col_name, col_type, nullable, *_ in desc_rows:
                if col_name.lower() == _RESTRICTED_COLUMN:
                    columns_info.append({
                        "name": col_name,
                        "type": col_type,
                        "nullable": nullable,
                        "note": _RESTRICTED_NOTE,
                    })
                    continue

                samples_raw = con.execute(
                    f'SELECT DISTINCT "{col_name}" FROM "{canonical}" '
                    f'WHERE "{col_name}" IS NOT NULL ORDER BY 1 LIMIT {_SAMPLE_LIMIT}'
                ).fetchall()
                columns_info.append({
                    "name": col_name,
                    "type": col_type,
                    "nullable": nullable,
                    "sample_values": [_json_safe(r[0]) for r in samples_raw],
                })

            return {
                "ok": True,
                "table": canonical,
                "row_count": row_count,
                "columns": columns_info,
            }
        except duckdb.Error as exc:
            return {"ok": False, "error": f"Schema inspection failed: {exc}"}
        finally:
            if con is not None:
                con.close()

    def read_rule(self, topic: str) -> dict[str, Any]:
        """Return the markdown playbook for a valid rule topic."""
        if not isinstance(topic, str) or topic not in VALID_TOPICS:
            return {
                "ok": False,
                "error": f"Unknown rule topic {topic!r}. Valid topics: {', '.join(VALID_TOPICS)}",
            }
        rule_path = self._rules_dir / f"{topic}.md"
        if not rule_path.exists():
            return {"ok": False, "error": f"Rule file missing for topic {topic!r}: {rule_path}"}
        return {
            "ok": True,
            "topic": topic,
            "content": rule_path.read_text(encoding="utf-8"),
        }

    def run_sql(self, sql: str) -> dict[str, Any]:
        """Execute read-only SQL, store full result by query_id, and return a trimmed preview."""
        prev_env = os.environ.get("CLAIMS_DB")
        override = self._db_path is not None and prev_env != self._db_path
        try:
            if override:
                os.environ["CLAIMS_DB"] = self._db_path
            result = execute_sql_with_advisories(sql)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        finally:
            if override:
                if prev_env is None:
                    os.environ.pop("CLAIMS_DB", None)
                else:
                    os.environ["CLAIMS_DB"] = prev_env

        self._query_seq += 1
        query_id = f"q{self._query_seq}"
        columns = result["columns"]
        full_rows = result["rows"]
        advisories = result.get("advisories", [])

        self._query_store[query_id] = {
            "sql": sql,
            "columns": columns,
            "rows": full_rows,
            "advisories": advisories,
        }
        preview_rows, truncated = _trim_rows(full_rows)
        return {
            "ok": True,
            "query_id": query_id,
            "columns": columns,
            "rows": preview_rows,
            "total_rows": len(full_rows),
            "truncated": truncated,
            "advisories": advisories,
        }

    def final_answer(
        self,
        status: str,
        answer: str,
        query_ids: list[str] | None = None,
        assumptions: list[str] | None = None,
    ) -> dict[str, Any]:
        """Validate and materialize the terminal contract payload from stored query results."""
        if status not in VALID_STATUSES:
            return {
                "ok": False,
                "error": f"Invalid status {status!r}. Must be one of {list(VALID_STATUSES)}.",
            }
        if not isinstance(answer, str) or not answer.strip():
            return {"ok": False, "error": "'answer' must be a non-empty string."}

        if query_ids is None:
            qids: list[str] = []
        elif isinstance(query_ids, list) and all(isinstance(q, str) for q in query_ids):
            qids = list(query_ids)
        else:
            return {"ok": False, "error": "'query_ids' must be a list of query_id strings."}

        unknown = [qid for qid in qids if qid not in self._query_store]
        if unknown:
            return {
                "ok": False,
                "error": f"Unknown query_id(s): {unknown}. Available: {sorted(self._query_store)}",
            }

        if status == "answered" and not qids:
            return {
                "ok": False,
                "error": "status='answered' requires at least one valid query_id from run_sql.",
            }
        if status == "declined" and qids:
            return {
                "ok": False,
                "error": "status='declined' must not cite query_ids.",
            }

        if assumptions is None:
            assump: list[str] = []
        elif isinstance(assumptions, list):
            assump = [str(a) for a in assumptions]
        else:
            return {"ok": False, "error": "'assumptions' must be a list of strings."}

        if status == "answered":
            tables = [
                {
                    "columns": self._query_store[qid]["columns"],
                    "rows": self._query_store[qid]["rows"],
                }
                for qid in qids
            ]
        else:
            tables = []
        sql_list = [self._query_store[qid]["sql"] for qid in qids]

        self._final_payload = {
            "status": status,
            "answer": answer,
            "tables": tables,
            "sql": sql_list,
            "assumptions": assump,
        }
        return {"ok": True, "status": status}

    def dispatch(self, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        """Dispatch a tool call by name, logging tool_call and tool_result via contract.trace."""
        args_dict = dict(args) if isinstance(args, dict) else {}
        trace("tool_call", name=name, args=args_dict)

        try:
            if name == "inspect_schema":
                result = self.inspect_schema(table=args_dict.get("table"))
            elif name == "read_rule":
                result = self.read_rule(topic=args_dict.get("topic", ""))
            elif name == "run_sql":
                result = self.run_sql(sql=args_dict.get("sql", ""))
            elif name == "final_answer":
                result = self.final_answer(
                    status=args_dict.get("status", ""),
                    answer=args_dict.get("answer", ""),
                    query_ids=args_dict.get("query_ids"),
                    assumptions=args_dict.get("assumptions"),
                )
            else:
                result = {"ok": False, "error": f"Unknown tool {name!r}."}
        except Exception as exc:
            result = {"ok": False, "error": f"Tool execution error in {name!r}: {exc}"}

        trace("tool_result", name=name, content=result)
        return result
