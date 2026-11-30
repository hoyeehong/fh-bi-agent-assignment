import json
import subprocess
import sys

import pytest

from sqlglot import exp

from sql_tool import (
    _validate_claim_diagnosis_projections,
    analyze_sql_advisories,
    execute_sql,
    execute_sql_with_advisories,
)

DB = "../ai_engineer_assignment/claims.duckdb"


@pytest.fixture(autouse=True)
def set_db(monkeypatch):
    monkeypatch.setenv("CLAIMS_DB", DB)


def test_valid_select_cte_union_and_count_star():
    assert execute_sql("SELECT count(*) AS n FROM drug")["rows"] == [[200]]
    assert execute_sql("SELECT count(*) AS n FROM drug;")["rows"] == [[200]]
    assert execute_sql("WITH x AS (SELECT drug_id FROM drug) SELECT count(*) FROM x")["rows"] == [[200]]
    assert len(execute_sql("(SELECT drug_id FROM drug LIMIT 1) UNION ALL (SELECT drug_id FROM drug LIMIT 1)")["rows"]) == 2
    assert execute_sql("SELECT count(*) AS n FROM claim_diagnosis")["rows"][0][0] > 0


@pytest.mark.parametrize("bad_sql", [
    "", "   ", ";",
    "DELETE FROM drug", "INSERT INTO drug VALUES (999, 'x', '1')", "UPDATE drug SET name='x'",
    "DROP TABLE drug", "ALTER TABLE drug ADD COLUMN x INT", "CREATE TABLE t AS SELECT 1",
    "COPY drug TO '/tmp/out.csv'", "PRAGMA table_info('drug')", "ATTACH '/tmp/x.db' AS x",
    "SET threads=1", "DESCRIBE claim_diagnosis", "SUMMARIZE claim_diagnosis",
    "SHOW TABLES", "SELECT * INTO new_tbl FROM drug",
    "WITH t AS (SELECT 1) INSERT INTO drug SELECT * FROM t",
    "SELECT count(*) FROM drug; DELETE FROM drug",
])
def test_blocks_writes_ddl_admin_and_multi_statement(bad_sql):
    with pytest.raises(Exception):
        execute_sql(bad_sql)


@pytest.mark.parametrize("leak_sql", [
    "SELECT diagnosis_note FROM claim_diagnosis LIMIT 1",
    'SELECT "DIAGNOSIS_NOTE" FROM claim_diagnosis LIMIT 1',
    "SELECT /* safe */ diagnosis_note FROM claim_diagnosis LIMIT 1",
    "SELECT length(diagnosis_note) FROM claim_diagnosis LIMIT 1",
    "SELECT claim_id FROM claim_diagnosis WHERE diagnosis_note LIKE '%Migraine%'",
    "SELECT 1 AS diagnosis_note FROM drug LIMIT 1",
    "SELECT * FROM claim_diagnosis LIMIT 1",
    "SELECT cd.* FROM claim_diagnosis cd LIMIT 1",
    "WITH t AS (SELECT * FROM claim_diagnosis) SELECT claim_id FROM t LIMIT 1",
    "SELECT * EXCLUDE (diagnosis_note) FROM claim_diagnosis LIMIT 1",
    "SELECT COLUMNS('.*') FROM claim_diagnosis LIMIT 1",
    "SELECT cd FROM claim_diagnosis cd LIMIT 1",
    "SELECT claim_diagnosis FROM claim_diagnosis LIMIT 1",
    "FROM claim_diagnosis LIMIT 1",
    "WITH t(a, b, c) AS (FROM claim_diagnosis) SELECT c FROM t LIMIT 1",
    "SELECT count(*) FROM (FROM claim_diagnosis) t(a, b, c) WHERE c LIKE '%a%'",
    "SELECT CAST(main.claim_diagnosis AS VARCHAR) FROM claim_diagnosis LIMIT 1",
    "SELECT count(*) FROM claim_diagnosis WHERE CAST(main.claim_diagnosis AS VARCHAR) LIKE '%a%'",
])
def test_blocks_diagnosis_note_and_wildcard_bypasses(leak_sql):
    with pytest.raises(Exception):
        execute_sql(leak_sql)


def test_validate_claim_diagnosis_projections_blocks_empty_select_expressions():
    empty_select = exp.Select(from_=exp.From(this=exp.to_table("claim_diagnosis")))
    with pytest.raises(PermissionError):
        _validate_claim_diagnosis_projections(empty_select, {"claim_diagnosis"})


def test_allows_qualified_claim_diagnosis_columns():
    res = execute_sql("SELECT count(main.claim_diagnosis.claim_id) AS n FROM main.claim_diagnosis")
    assert res["columns"] == ["n"]
    assert res["rows"][0][0] > 0


@pytest.mark.parametrize("io_sql", [
    "SELECT * FROM read_csv('claims.csv')",
    "SELECT * FROM read_parquet('x.parquet')",
    "SELECT * FROM read_json_auto('x.json')",
    "SELECT * FROM glob('*')",
    "SELECT * FROM '../ai_engineer_assignment/csv/drug.csv'",
    "SELECT * FROM 'claims.csv'",
    "SELECT * FROM duckdb_secrets()",
    "SELECT * FROM duckdb_columns()",
    "SELECT * FROM information_schema.columns",
    "SELECT current_setting('access_mode')",
    "SELECT getenv('PATH')",
])
def test_blocks_external_io_and_metadata(io_sql):
    with pytest.raises(Exception):
        execute_sql(io_sql)


def test_execute_sql_normalizes_decimal_and_dates():
    res = execute_sql(
        "SELECT claim_amt, visit_date, loaded_at FROM claim "
        "WHERE claim_amt IS NOT NULL AND visit_date IS NOT NULL AND loaded_at IS NOT NULL LIMIT 1"
    )
    assert res["columns"] == ["claim_amt", "visit_date", "loaded_at"]
    amt, vdate, loaded = res["rows"][0]
    assert isinstance(amt, float)
    assert isinstance(vdate, str) and len(vdate) == 10
    assert isinstance(loaded, str) and "T" in loaded


def test_advisories_detect_common_bi_traps():
    adv_un_dedup = analyze_sql_advisories("SELECT sum(claim_amt / currency_rate) FROM claim")
    assert any("dedup" in a.lower() or "loaded_at" in a.lower() for a in adv_un_dedup)
    adv_fanout = analyze_sql_advisories("SELECT sum(c.claim_amt) FROM claim c LEFT JOIN claim_diagnosis cd ON c.claim_id = cd.claim_id")
    assert any("fan-out" in a.lower() or "claim_diagnosis" in a.lower() for a in adv_fanout)
    adv_drug_fanout = analyze_sql_advisories("SELECT sum(c.grand_total) FROM claim c LEFT JOIN claim_drug d ON c.claim_id = d.claim_id")
    assert any("fan-out" in a.lower() or "claim_drug" in a.lower() for a in adv_drug_fanout)
    assert any("grand_total" in a.lower() for a in adv_drug_fanout)
    adv_lookup = analyze_sql_advisories(
        "WITH lc AS (SELECT * FROM claim QUALIFY row_number() OVER (PARTITION BY claim_id ORDER BY loaded_at DESC) = 1) "
        "SELECT l.descr, count(*) FROM lc LEFT JOIN provider p ON lc.provider_id = p.provider_id "
        "LEFT JOIN lookup l ON p.region = l.value GROUP BY 1"
    )
    assert any("lookup" in a.lower() or "distinct" in a.lower() for a in adv_lookup)
    adv_inner = analyze_sql_advisories("SELECT p.country_code, count(*) FROM claim c JOIN provider p ON c.provider_id = p.provider_id GROUP BY 1")
    assert any("left join" in a.lower() for a in adv_inner)
    adv_fx = analyze_sql_advisories(
        "SELECT sum(claim_amt * currency_rate) FROM claim "
        "QUALIFY row_number() OVER (PARTITION BY claim_id ORDER BY loaded_at DESC) = 1"
    )
    assert any("currency_rate" in a.lower() or "divide" in a.lower() for a in adv_fx)
    adv_clock = analyze_sql_advisories("SELECT count(*) FROM claim WHERE visit_date <= CURRENT_DATE")
    assert any("as-of" in a.lower() or "clock" in a.lower() for a in adv_clock)
    adv_now = analyze_sql_advisories("SELECT count(*) FROM claim WHERE loaded_at <= NOW()")
    assert any("as-of" in a.lower() or "clock" in a.lower() for a in adv_now)


def test_advisories_empty_for_clean_query_and_execute_with_advisories():
    clean_sql = (
        "WITH lc AS ("
        "  SELECT claim_id, provider_id, claim_amt, currency_rate, visit_date, approved_on, voided_on "
        "  FROM claim QUALIFY row_number() OVER (PARTITION BY claim_id ORDER BY loaded_at DESC) = 1"
        "), reg AS (SELECT DISTINCT value, descr FROM lookup WHERE type = 'PROVIDER_REGION') "
        "SELECT COALESCE(r.descr, 'Unknown') AS region, sum(lc.claim_amt / lc.currency_rate) AS sgd "
        "FROM lc "
        "LEFT JOIN provider p ON lc.provider_id = p.provider_id "
        "LEFT JOIN reg r ON p.region = r.value "
        "WHERE lc.approved_on IS NOT NULL AND lc.voided_on IS NULL AND lc.visit_date <= DATE '2026-11-30' "
        "GROUP BY 1"
    )
    assert analyze_sql_advisories(clean_sql) == []
    clean_preagg_sql = (
        "WITH lc AS ("
        "  SELECT claim_id, claim_amt, currency_rate FROM claim "
        "  QUALIFY row_number() OVER (PARTITION BY claim_id ORDER BY loaded_at DESC) = 1"
        "), dx AS (SELECT claim_id, count(DISTINCT icd_id) AS n_dx FROM claim_diagnosis GROUP BY claim_id) "
        "SELECT sum(lc.claim_amt / lc.currency_rate) FROM lc LEFT JOIN dx ON lc.claim_id = dx.claim_id"
    )
    assert analyze_sql_advisories(clean_preagg_sql) == []
    res = execute_sql_with_advisories("SELECT sum(claim_amt / currency_rate) AS total FROM claim")
    assert res["columns"] == ["total"]
    assert len(res["rows"]) == 1
    assert any("dedup" in a.lower() or "loaded_at" in a.lower() for a in res["advisories"])
    with pytest.raises(Exception):
        execute_sql_with_advisories("DELETE FROM drug")


def test_run_sql_cli_roundtrip():
    p = subprocess.run([sys.executable, "run_sql.py", "--sql", "SELECT count(*) AS n FROM drug"], capture_output=True, text=True, check=True)
    assert json.loads(p.stdout) == {"ok": True, "columns": ["n"], "rows": [[200]]}
    p2 = subprocess.run([sys.executable, "run_sql.py", "--sql", "SELECT * FROM claim_diagnosis LIMIT 1"], capture_output=True, text=True, check=True)
    assert json.loads(p2.stdout)["ok"] is False
