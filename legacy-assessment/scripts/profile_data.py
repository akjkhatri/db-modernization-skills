#!/usr/bin/env python3
"""Profile the legacy DATA (not just its structure) so the business is asked about facts, not guesses.

The catalog says what columns exist; profiling says what is actually in them: orphan rows behind
undeclared relationships, duplicate keys, placeholder dates (1900-01-01, 9999-12-31), codes that
differ only by case or spaces (gbp / GBP), dates kept as text that don't parse, mostly-empty
columns, and amounts with more decimals than the currency allows. Findings feed the assessment
report and become SME questions, before any target model is designed.

Two steps, so no database driver is needed and nothing runs against legacy without a person:

  profile_data.py plan   [--root R] [--sample-percent P] [--tables public.a,public.b]
      writes .dbmod/legacy/profiling/profile.sql (PostgreSQL; read-only SELECTs into a temp table)
      Run it yourself against legacy, e.g.
        psql "<legacy connection>" -q -f .dbmod/legacy/profiling/profile.sql > .dbmod/legacy/profiling/profile_result.csv
      Other databases: adapt the SQL, keeping the CSV shape (table_name,column_name,metric,value,detail).
  profile_data.py plan --dialect ansi|sqlserver   portable SQL for legacy that isn't PostgreSQL (Oracle, DB2, SQL Server):
      one SELECT; export its result as CSV with a header row
  profile_data.py ingest [--root R] --file .dbmod/legacy/profiling/profile_result.csv
      writes .dbmod/legacy/profile.json: per-table/column metrics and findings DP-0001.. (LA-DAT-*),
      with stable ids and review status kept across re-profiling.
  Then re-run build_report.py: the "Data profile" section and the SME questions come from it.
  Settle a finding like any other: review.py finding DP-0003 accepted-risk --note "..."

Sampling (--sample-percent) uses TABLESAMPLE SYSTEM on each table: fast on big tables, but counts
are then estimates and an orphan or duplicate can be missed. The profile records that it was sampled.
"""
import argparse
import csv
import hashlib
import os
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _dbmod as d  # noqa: E402

DEFAULTS = {"placeholder_dates": ["1900-01-01", "1899-12-30", "1753-01-01", "0001-01-01", "1970-01-01",
                                  "9999-12-31", "9999-01-01", "2099-12-31", "3000-01-01"],
            "mostly_null_percent": 95, "max_values": 20, "examples": 5, "money_decimals": 2}
CODE_TOKENS = {"flg", "flag", "cd", "code", "typ", "type", "sts", "status", "method", "currency", "ccy", "ind",
               "kind", "cat", "class", "grp", "lvl", "level", "mode", "src", "channel"}
DATE_TOKENS = {"dt", "date", "day", "dob"}
MONEY_TOKENS = {"amt", "amount", "price", "cost", "total", "balance", "bal", "fee", "charge", "tax", "vat",
                "lmt", "limit", "premium", "principal", "interest", "credit", "debit", "payment", "refund"}
SEV = {"LA-DAT-001": "high", "LA-DAT-002": "high", "LA-DAT-003": "medium", "LA-DAT-004": "medium",
       "LA-DAT-005": "low", "LA-DAT-006": "medium", "LA-DAT-007": "medium", "LA-DAT-008": "medium",
       "LA-DAT-009": "low", "LA-DAT-010": "low"}


def qi(n):
    return n if n.islower() and n.replace("_", "").isalnum() and not n[0].isdigit() else '"' + n.replace('"', '""') + '"'


def lit(s):
    return "'" + str(s).replace("'", "''") + "'"


def settings(root):
    p = dict(DEFAULTS)
    p.update((d.load_standards(root) or {}).get("profiling") or {})
    return p


def plan_portable(root, a, cat, cfg, rels, tabs):
    """One SELECT ... UNION ALL in portable SQL (v2.0): Oracle, DB2 and others ('ansi'), or SQL Server ('sqlserver').
    No temp table, regex or arrays: the client exports the result set as CSV with a header row. Not covered here:
    text dates that don't parse (no portable regex) and examples for orphans/duplicates beyond one value."""
    ss = a.dialect == "sqlserver"
    V = "VARCHAR(4000)" if ss else "VARCHAR(4000)"

    def dlit(x):
        return f"CAST('{x}' AS DATE)" if ss else f"DATE '{x}'"

    def s_(x):
        return f"CAST({x} AS {V})"
    md = int(cfg["money_decimals"])
    ph = ", ".join(dlit(x) for x in cfg["placeholder_dates"] if not (ss and x < "1753"))
    ph_txt = ", ".join(lit(x.replace("-", "")) for x in cfg["placeholder_dates"]) + ", '00000000', '0'"
    parts = []

    def row(t, c, m, v, det, frm, extra=""):
        parts.append(f"SELECT {lit(t)} AS table_name, {lit(c)} AS column_name, {lit(m)} AS metric, {s_(v)} AS value, "
                     f"{s_(det) if det != 'NULL' else 'CAST(NULL AS ' + V + ')'} AS detail FROM {frm}{extra}")
    for key, t in sorted(tabs.items()):
        src = f"{qi(t['schema'])}.{qi(t['name'])}"
        row(key, "", "rows", "COUNT(*)", "'exact'", src)
        bad_types = False
        for c in t["columns"]:
            col, fam, toks = qi(c["name"]), d.type_family(c.get("data_type") or c.get("type") or ""), set(d.tokens(c["name"]))
            if fam in ("json", "bin", "other"):
                bad_types = True
                row(key, c["name"], "nulls", f"SUM(CASE WHEN {col} IS NULL THEN 1 ELSE 0 END)", "NULL", src)
                continue
            row(key, c["name"], "nulls", f"SUM(CASE WHEN {col} IS NULL THEN 1 ELSE 0 END)", "NULL", src)
            row(key, c["name"], "distinct", f"COUNT(DISTINCT {col})", "NULL", src)
            if fam == "str":
                row(key, c["name"], "empty", f"SUM(CASE WHEN {col} = '' THEN 1 ELSE 0 END)", "NULL", src)
                row(key, c["name"], "padded", f"SUM(CASE WHEN {col} <> TRIM({col}) THEN 1 ELSE 0 END)", "NULL", src)
                if (c.get("max_length") or 999) <= 30 or toks & CODE_TOKENS:
                    row(key, c["name"], "case_variants", f"COUNT(DISTINCT {col}) - COUNT(DISTINCT UPPER(TRIM({col})))", "NULL", src)
                if toks & DATE_TOKENS:
                    row(key, c["name"], "placeholder_dates", f"SUM(CASE WHEN REPLACE(TRIM({col}), '-', '') IN ({ph_txt}) THEN 1 ELSE 0 END)", "NULL", src)
            if fam in ("date", "ts", "tstz"):
                row(key, c["name"], "min", f"MIN({col})", "NULL", src)
                row(key, c["name"], "max", f"MAX({col})", "NULL", src)
                row(key, c["name"], "placeholder_dates", f"SUM(CASE WHEN CAST({col} AS DATE) IN ({ph}) THEN 1 ELSE 0 END)", "NULL", src)
            if fam in ("int", "num", "float", "money"):
                nx = f"CAST({col} AS DECIMAL(38,10))"
                row(key, c["name"], "min", f"MIN({nx})", "NULL", src)
                row(key, c["name"], "max", f"MAX({nx})", "NULL", src)
                row(key, c["name"], "negatives", f"SUM(CASE WHEN {nx} < 0 THEN 1 ELSE 0 END)", "NULL", src)
                if fam in ("num", "float", "money") and (toks & MONEY_TOKENS or fam == "money"):
                    row(key, c["name"], "sub_unit", f"SUM(CASE WHEN {nx} <> ROUND({nx}, {md}) THEN 1 ELSE 0 END)", "NULL", src)
            if fam in ("str", "bool") and (toks & CODE_TOKENS or (c.get("max_length") or 999) <= 3 or fam == "bool"):
                val = s_("COALESCE(" + s_(col) + ", '(null)')")
                cnt = s_("COUNT(*)")
                parts.append(f"SELECT {lit(key)}, {lit(c['name'])}, 'value', {val}, {cnt} FROM {src} GROUP BY {col}")
        if not t.get("primary_key") and not bad_types:
            allc = ", ".join(qi(c["name"]) for c in t["columns"])
            parts.append(f"SELECT {lit(key)}, '', 'duplicate_rows', {s_('COALESCE(SUM(n - 1), 0)')}, CAST(NULL AS {V}) "
                         f"FROM (SELECT COUNT(*) AS n FROM {src} GROUP BY {allc} HAVING COUNT(*) > 1) dup")
    for r in rels:
        if r["table"] not in tabs or r["ref_table"] not in cat["tables"]:
            continue
        ct, pt = cat["tables"][r["table"]], cat["tables"][r["ref_table"]]
        ccols = {c["name"].lower(): c for c in ct["columns"]}
        pcols = {c["name"].lower(): c for c in pt["columns"]}
        if not all(x.lower() in ccols for x in r["columns"]) or not all(x.lower() in pcols for x in r["ref_columns"]):
            continue
        conds = " AND ".join(f"TRIM({s_('p.' + qi(pcols[pc.lower()]['name']))}) = TRIM({s_('c.' + qi(ccols[cc.lower()]['name']))})"
                             for cc, pc in zip(r["columns"], r["ref_columns"]))
        notnull = " AND ".join(f"c.{qi(ccols[x.lower()]['name'])} IS NOT NULL" for x in r["columns"])
        first = qi(ccols[r["columns"][0].lower()]["name"])
        rel = f"{','.join(r['columns'])}->{r['ref_table']}.{','.join(r['ref_columns'])}"
        parts.append(f"SELECT {lit(r['table'])}, {lit(rel)}, 'orphans', {s_('COUNT(*)')}, {s_('MIN(' + s_('c.' + first) + ')')} "
                     f"FROM {qi(ct['schema'])}.{qi(ct['name'])} c WHERE {notnull} AND NOT EXISTS "
                     f"(SELECT 1 FROM {qi(pt['schema'])}.{qi(pt['name'])} p WHERE {conds})")
    head = [f"-- Data profile, portable SQL for {'SQL Server 2017+' if ss else 'Oracle 12c+, DB2 and other ANSI databases'} "
            "(generated by profile_data.py plan --dialect).",
            "-- One result set. Export it as CSV WITH a header row (table_name,column_name,metric,value,detail), then",
            "--   profile_data.py ingest --file <that csv>",
            "-- Not covered in portable SQL: text dates that don't parse; examples beyond one value per orphan check.",
            "-- If one table fails (permissions, an odd type), remove its lines and run the rest; profile it separately.",
            f"-- {len(tabs)} table(s), full scan (sampling syntax differs per database: add it per table if needed)."]
    return "\n".join(head) + "\n" + "\nUNION ALL\n".join(parts) + ";\n"


def plan(root, a):
    cat = d.load_catalog(root)
    cfg = settings(root)
    rels = [r for r in d.load_json(d.mem(root, "legacy", "relationships.json"), default={"relationships": []})["relationships"]
            if r.get("status") != "rejected"]
    want = {x.strip().lower() for x in a.tables.split(",")} if a.tables else None
    tabs = {k: t for k, t in cat["tables"].items() if t.get("kind", "table") == "table" and (not want or k in want)}
    if a.dialect != "postgres":
        os.makedirs(d.mem(root, "legacy", "profiling"), exist_ok=True)
        p = d.mem(root, "legacy", "profiling", f"profile_{a.dialect}.sql")
        d.write_text(p, plan_portable(root, a, cat, cfg, rels, tabs))
        print(f"wrote {os.path.relpath(p, root)} ({len(tabs)} tables, {a.dialect} SQL: one result set, export it as CSV with a header)")
        print("  profile_data.py ingest --file <exported csv>")
        return
    samp = f" TABLESAMPLE SYSTEM ({float(a.sample_percent)})" if a.sample_percent else ""
    ph = ", ".join(lit(x) for x in cfg["placeholder_dates"])
    ph_txt = ", ".join(lit(x.replace("-", "")) for x in cfg["placeholder_dates"]) + ", '00000000', '0'"
    md = int(cfg["money_decimals"])
    out = ["-- Data profile of the legacy database, generated by profile_data.py plan. Read-only: SELECTs only,",
           "-- results collected in a temp table and written as CSV to stdout. Run with psql -q.",
           f"-- {len(tabs)} table(s)" + (f", sampled at {a.sample_percent}% (TABLESAMPLE SYSTEM)" if samp else ", full scan"),
           "\\set QUIET on", "SET client_min_messages = warning;",
           "CREATE TEMP TABLE profile_out (table_name text, column_name text, metric text, value text, detail text);", ""]

    def block(key, stmts):
        body = "\n  ".join(s.rstrip(";") + ";" for s in stmts)
        return (f"DO $p$ BEGIN\n  {body}\nEXCEPTION WHEN OTHERS THEN\n"
                f"  INSERT INTO profile_out VALUES ({lit(key)}, '', 'error', SQLERRM, NULL);\nEND $p$;")

    for key, t in sorted(tabs.items()):
        src = f"{qi(t['schema'])}.{qi(t['name'])}"
        st = [f"INSERT INTO profile_out SELECT {lit(key)}, '', 'rows', count(*)::text, {lit('sampled' if samp else 'exact')} FROM {src}{samp}"]
        for c in t["columns"]:
            col, fam, toks = qi(c["name"]), d.type_family(c.get("data_type") or c.get("type") or ""), set(d.tokens(c["name"]))
            cn = lit(c["name"])
            aggs = [f"count(*) FILTER (WHERE {col} IS NULL)"]
            names = ["nulls"]
            if fam not in ("json", "bin", "other"):
                aggs.append(f"count(DISTINCT {col})"); names.append("distinct")
            if fam == "str":
                aggs += [f"count(*) FILTER (WHERE {col} = '')", f"count(*) FILTER (WHERE {col} <> btrim({col}))"]
                names += ["empty", "padded"]
                short = (c.get("max_length") or 999) <= 30 or toks & CODE_TOKENS
                if short:
                    aggs.append(f"count(DISTINCT {col}) - count(DISTINCT upper(btrim({col})))"); names.append("case_variants")
                if toks & DATE_TOKENS:
                    aggs += [f"count(*) FILTER (WHERE {col} IS NOT NULL AND btrim({col}) <> '' AND btrim({col}) !~ "
                             r"'^(\d{8}|\d{4}-\d{2}-\d{2}([ T].*)?|\d{2}/\d{2}/\d{4}( .*)?)$')",
                             f"count(*) FILTER (WHERE replace(btrim({col}), '-', '') IN ({ph_txt}))"]
                    names += ["unparseable_dates", "placeholder_dates"]
            if fam in ("date", "ts", "tstz"):
                aggs += [f"min({col})::text", f"max({col})::text", f"count(*) FILTER (WHERE {col}::date IN ({ph}))"]
                names += ["min", "max", "placeholder_dates"]
            if fam in ("int", "num", "float", "money"):
                aggs += [f"min({col})::text", f"max({col})::text", f"count(*) FILTER (WHERE {col} < 0::{'money' if fam == 'money' else 'numeric'})"]
                names += ["min", "max", "negatives"]
                if fam in ("num", "float", "money") and (toks & MONEY_TOKENS or fam == "money"):
                    aggs.append(f"count(*) FILTER (WHERE {col}::numeric <> round({col}::numeric, {md}))"); names.append("sub_unit")
            st.append(f"INSERT INTO profile_out SELECT {lit(key)}, {cn}, m, v, NULL FROM (SELECT "
                      + ", ".join(f"({x})::text AS {n}" for x, n in zip(aggs, names)) + f" FROM {src}{samp}) s, "
                      + "LATERAL (VALUES " + ", ".join(f"({lit(n)}, s.{n})" for n in names) + ") AS x(m, v)")
            if fam in ("str", "bool") and (toks & CODE_TOKENS or (c.get("max_length") or 999) <= 3 or fam == "bool"):
                st.append(f"INSERT INTO profile_out SELECT {lit(key)}, {cn}, 'value', coalesce({col}::text, '(null)'), count(*)::text "
                          f"FROM {src}{samp} GROUP BY {col} ORDER BY count(*) DESC LIMIT {int(cfg['max_values'])}")
        # keys that other tables rely on (relationships) but this table does not enforce (no PK / unique on them)
        enforced = {tuple(x.lower() for x in t.get("primary_key") or [])} | {tuple(x.lower() for x in u) for u in t.get("unique_constraints") or []}
        for kc in sorted({tuple(r["ref_columns"]) for r in rels if r["ref_table"] == key}):
            if tuple(x.lower() for x in kc) in enforced:
                continue
            cols = ", ".join(qi(x) for x in kc)
            st.append(f"INSERT INTO profile_out SELECT {lit(key)}, {lit(','.join(kc))}, 'duplicate_keys', count(*)::text, "
                      f"(array_to_string((array_agg(k ORDER BY n DESC))[1:{int(cfg['examples'])}], ', ')) "
                      f"FROM (SELECT concat_ws('|', {cols}) AS k, count(*) AS n FROM {src}{samp} "
                      f"WHERE {' AND '.join(qi(x) + ' IS NOT NULL' for x in kc)} GROUP BY {cols} HAVING count(*) > 1) dup")
        if not t.get("primary_key"):
            st.append(f"INSERT INTO profile_out SELECT {lit(key)}, '', 'duplicate_rows', (count(*) - count(DISTINCT md5(x::text)))::text, NULL "
                      f"FROM {src}{samp} x")
        out.append(f"-- {key}")
        out.append(block(key, st))
    # orphans: child rows whose key has no parent (declared FKs are checked too: they may be disabled / NOT VALID)
    for r in rels:
        if r["table"] not in tabs or r["ref_table"] not in cat["tables"]:
            continue
        ct, pt = cat["tables"][r["table"]], cat["tables"][r["ref_table"]]
        ccols = {c["name"].lower(): c for c in ct["columns"]}
        pcols = {c["name"].lower(): c for c in pt["columns"]}
        if not all(x.lower() in ccols for x in r["columns"]) or not all(x.lower() in pcols for x in r["ref_columns"]):
            continue
        conds = []
        for cc, pc in zip(r["columns"], r["ref_columns"]):
            a_, b_ = ccols[cc.lower()], pcols[pc.lower()]
            same = d.base_type(a_.get("data_type") or "") == d.base_type(b_.get("data_type") or "")
            conds.append(f"p.{qi(b_['name'])} = c.{qi(a_['name'])}" if same
                         else f"btrim(p.{qi(b_['name'])}::text) = btrim(c.{qi(a_['name'])}::text)")
        notnull = " AND ".join(f"c.{qi(ccols[x.lower()]['name'])} IS NOT NULL" for x in r["columns"])
        kexpr = "concat_ws('|', " + ", ".join(f"c.{qi(ccols[x.lower()]['name'])}" for x in r["columns"]) + ")"
        rel = f"{','.join(r['columns'])}->{r['ref_table']}.{','.join(r['ref_columns'])}"
        out.append(f"-- orphans {r['table']}.{rel} ({r['source']})")
        out.append(block(r["table"], [
            f"INSERT INTO profile_out SELECT {lit(r['table'])}, {lit(rel)}, 'orphans', count(*)::text, "
            f"array_to_string((array_agg(DISTINCT {kexpr}))[1:{int(cfg['examples'])}], ', ') "
            f"FROM {qi(ct['schema'])}.{qi(ct['name'])}{samp} c WHERE {notnull} AND NOT EXISTS "
            f"(SELECT 1 FROM {qi(pt['schema'])}.{qi(pt['name'])} p WHERE {' AND '.join(conds)})"]))
    out += ["", "COPY (SELECT * FROM profile_out ORDER BY table_name, column_name, metric, value) TO STDOUT WITH CSV HEADER;"]
    os.makedirs(d.mem(root, "legacy", "profiling"), exist_ok=True)
    p = d.mem(root, "legacy", "profiling", "profile.sql")
    d.write_text(p, "\n".join(out) + "\n")
    print(f"wrote {os.path.relpath(p, root)} ({len(tabs)} tables, {sum(1 for x in out if x.startswith('-- orphans'))} relationship checks"
          + (f", sampled at {a.sample_percent}%" if samp else "") + ")")
    print("Run it against legacy (read-only), then ingest:")
    print(f'  psql "<legacy connection>" -q -f {os.path.relpath(p, root)} > .dbmod/legacy/profiling/profile_result.csv')
    print("  profile_data.py ingest --file .dbmod/legacy/profiling/profile_result.csv")


def ingest(root, a):
    cfg = settings(root)
    cat = d.load_catalog(root)
    raw = open(a.file, encoding="utf-8").read()
    lines = raw.splitlines()
    try:
        start = next(i for i, l in enumerate(lines) if l.strip().lower().startswith("table_name,column_name,metric"))
    except StopIteration:
        d.die("no 'table_name,column_name,metric,value,detail' header in the file: is it the output of profile.sql?")
    rows = list(csv.DictReader(lines[start:]))
    tables, errors, orphans, dups = {}, {}, [], []
    sampled = False
    for r in rows:
        t, c, m, v, det = r["table_name"], r["column_name"], r["metric"], r["value"], r.get("detail")
        if m == "error":
            errors[t] = v
            continue
        tb = tables.setdefault(t, {"rows": None, "columns": {}})
        if m == "rows":
            tb["rows"] = int(v)
            sampled = sampled or det == "sampled"
        elif m == "orphans":
            if int(v or 0):
                orphans.append({"table": t, "relationship": c, "rows": int(v), "examples": det})
        elif m == "duplicate_rows":
            if int(v or 0):
                dups.append({"table": t, "columns": "", "keys": int(v), "examples": None, "rows": True})
        elif m == "duplicate_keys":
            if int(v or 0):
                dups.append({"table": t, "columns": c, "keys": int(v), "examples": det})
        elif m == "value":
            tb["columns"].setdefault(c, {}).setdefault("values", []).append([v, int(det)])
        else:
            tb["columns"].setdefault(c, {})[m] = int(v) if v not in (None, "") and v.lstrip("-").isdigit() and m not in ("min", "max") else v

    F = []

    def add(rule, obj, msg, evidence, rec, sev=None):
        F.append({"rule": rule, "severity": sev or SEV[rule], "category": "data", "object": obj, "message": msg,
                  "evidence": evidence, "recommendation": rec, "status": "open"})

    for o in orphans:
        rel = o["relationship"]
        add("LA-DAT-001", f"{o['table']}.{rel.split('->')[0]}", f"{o['rows']} row(s) reference a missing parent ({rel})",
            f"e.g. {o['examples']}", "decide per row: fix at source, migrate under a placeholder parent, or archive (filter + ADR)")
    for x in dups:
        if x.get("rows"):
            add("LA-DAT-002", x["table"], f"{x['keys']} exact duplicate row(s), and the table has no primary key",
                f"{x['keys']} extra cop{'y' if x['keys'] == 1 else 'ies'}",
                "decide whether duplicates are real events (keep, add a key) or load errors (de-duplicate)", sev="medium")
            continue
        add("LA-DAT-002", f"{x['table']}.{x['columns']}", f"{x['keys']} key value(s) appear on more than one row, and other tables rely on this key",
            f"e.g. {x['examples']}", "find the real row per key with the business; the load's id maps need one row per legacy key")
    for t, tb in sorted(tables.items()):
        n = tb["rows"] or 0
        if n == 0:
            add("LA-DAT-010", t, "table is empty", "0 rows" + (" in the sample" if sampled else ""),
                "retirement candidate: confirm nothing writes to it")
            continue
        for c, m in sorted(tb["columns"].items()):
            obj = f"{t}.{c}"
            ph = m.get("placeholder_dates") or 0
            if ph:
                add("LA-DAT-003", obj, f"{ph} placeholder date(s) such as 1900-01-01 or 9999-12-31",
                    f"{ph} of {n} rows; range {m.get('min', '?')} to {m.get('max', '?')}" if m.get("min") else f"{ph} of {n} rows",
                    "agree with the business what they mean (unknown, not applicable, open-ended): usually NULL in the target")
            vals = m.get("values") or []
            cv = m.get("case_variants") or 0
            if cv:
                ex = ", ".join(f"{v} ({k})" for v, k in vals[:int(cfg['max_values'])])
                add("LA-DAT-004", obj, f"{cv} code value(s) differ only by case or spaces", ex or f"{cv} variant(s)",
                    "map the variants to one code in the transform (upper/trim) once the business confirms they mean the same")
            pad = m.get("padded") or 0
            if pad:
                add("LA-DAT-005", obj, f"{pad} value(s) with leading or trailing spaces", f"{pad} of {n} rows",
                    "trim in the transform; check uniqueness after trimming")
            bad = m.get("unparseable_dates") or 0
            if bad:
                add("LA-DAT-006", obj, f"{bad} value(s) stored as text don't parse as dates", f"{bad} of {n} rows",
                    "decide what they become (NULL, a default, or fix at source) before the transform casts them")
            nulls = m.get("nulls") or 0
            if n and nulls * 100 >= float(cfg["mostly_null_percent"]) * n and nulls < n:
                add("LA-DAT-007", obj, f"mostly empty: {round(nulls * 100 / n)}% NULL", f"{n - nulls} of {n} rows have a value",
                    "ask whether it is still used; retire it or keep it nullable")
            elif n and nulls == n:
                add("LA-DAT-007", obj, "always NULL", f"0 of {n} rows have a value", "retirement candidate", sev="low")
            sub = m.get("sub_unit") or 0
            if sub:
                add("LA-DAT-008", obj, f"{sub} amount(s) with more than {cfg['money_decimals']} decimal places",
                    f"{sub} of {n} rows; range {m.get('min', '?')} to {m.get('max', '?')}",
                    "agree the rounding rule with finance (standards data_migration.reconcile.rounding) before the transform rounds")
            if m.get("empty") and nulls:
                add("LA-DAT-009", obj, f"both NULL ({nulls}) and empty string ({m['empty']}) are used",
                    "two ways to say 'no value'", "decide if they mean the same; usually both become NULL")

    p = d.mem(root, "legacy", "profile.json")
    old = d.load_json(p, default={"findings": []})["findings"]
    old_by = {(f["rule"], f["object"]): f for f in old if f.get("status") != "not-detected"}
    nxt = max([int(f["id"].split("-")[1]) for f in old] + [0]) + 1
    live = set()
    for f in F:
        k = (f["rule"], f["object"])
        live.add(k)
        o = old_by.get(k)
        if o:
            f["id"], f["status"] = o["id"], o.get("status", "open")
            if o.get("note"):
                f["note"] = o["note"]
        else:
            f["id"] = f"DP-{nxt:04d}"
            nxt += 1
    for k, o in old_by.items():
        if k not in live:
            F.append(dict(o, status="not-detected", note=(o.get("note", "") + f" no longer detected {d.now_iso()[:10]}").strip()))
    F += [f for f in old if f.get("status") == "not-detected" and f["id"] not in {x["id"] for x in F}]
    order = ["critical", "high", "medium", "low", "info"]
    F.sort(key=lambda f: (order.index(f["severity"]), f["object"]))
    missing = sorted(k for k, t in cat["tables"].items() if t.get("kind", "table") == "table" and k not in tables and k not in errors)
    live_f = [f for f in F if f["status"] != "not-detected"]
    d.save_json(p, {"generated_at": d.now_iso(), "source_file": os.path.basename(a.file),
                    "sha256": hashlib.sha256(raw.encode()).hexdigest(), "sampled": sampled,
                    "summary": {"tables_profiled": len(tables), "rows": sum(t["rows"] or 0 for t in tables.values()),
                                "errors": len(errors), "not_profiled": len(missing),
                                "findings_by_rule": {r: sum(1 for f in live_f if f["rule"] == r) for r in sorted({f["rule"] for f in live_f})}},
                    "tables": tables, "errors": errors, "not_profiled": missing, "findings": F})
    d.journal(root, "legacy-assessment", "profile-ingest",
              f"{len(tables)} tables, {len(live_f)} data findings" + (" (sampled)" if sampled else ""))
    print(f"profile.json: {len(tables)} tables profiled{' (sampled)' if sampled else ''}, {len(live_f)} data finding(s)"
          + (f", {len(errors)} table(s) failed" if errors else "") + (f", {len(missing)} not profiled" if missing else ""))
    for f in live_f:
        if f["severity"] in ("high", "medium"):
            print(f"  {f['id']} {f['severity']:<6} {f['object']}: {f['message']}")
    for t, e in errors.items():
        print(f"  ERROR {t}: {e}")
    print("Next: build_report.py (Data profile section + SME questions)")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan")
    p.add_argument("--sample-percent", type=float)
    p.add_argument("--tables")
    p.add_argument("--dialect", choices=["postgres", "ansi", "sqlserver"], default="postgres",
                   help="postgres (default): temp table + COPY via psql; ansi / sqlserver: one portable SELECT to export as CSV")
    i = sub.add_parser("ingest")
    i.add_argument("--file", required=True)
    a = ap.parse_args()
    root = d.find_root(a.root)
    {"plan": plan, "ingest": ingest}[a.cmd](root, a)


if __name__ == "__main__":
    main()
