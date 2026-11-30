"""Cutover and security files for a context's data migration (v2.0). Used by generate_data_migration.py.

Cutover:  03_load_batched.sql (commits per batch, resumes after a failure), 06_delta.sql (rows added or
          changed in legacy since the load; rows deleted in legacy reported, never deleted), 07_timings.sql
          (step timings per rehearsal vs the cutover window), 99_rollback.sql, CUTOVER.md (runbook, go/no-go).
Security: legacy foreign tables limited to the columns the mapping uses, 91_grants.sql, 92_mask_test_copy.sql,
          98_purge_id_maps.sql (id maps hold legacy keys, which can be personal data).
"""
import os
import re

import _dbmod as d
from generate_migration import qi


def lit(s):
    return "'" + str(s).replace("'", "''") + "'"


def log(mapsch, ctx, ver, step, phase):
    """A run-log entry, silent in psql output (DO, not SELECT)."""
    return f"DO $log$ BEGIN PERFORM {mapsch}.log_step({lit(ctx)}, {lit('v' + str(ver))}, {lit(step)}, {lit(phase)}); END $log$;\n"


def prerequisite_sql(mapsch):
    return [
        f"-- run log: one row per step and rehearsal (SET dbmod.rehearsal = 'R1' in the session to label a rehearsal)",
        f"CREATE TABLE IF NOT EXISTS {mapsch}.run_log (id bigserial PRIMARY KEY, context text NOT NULL, version text NOT NULL, step text NOT NULL,",
        "  rehearsal text NOT NULL, started_at timestamptz NOT NULL DEFAULT clock_timestamp(), finished_at timestamptz);",
        f"CREATE OR REPLACE FUNCTION {mapsch}.log_step(p_ctx text, p_ver text, p_step text, p_phase text) RETURNS void LANGUAGE plpgsql AS $f$",
        "BEGIN",
        "  IF p_phase = 'start' THEN",
        f"    INSERT INTO {mapsch}.run_log (context, version, step, rehearsal)",
        "    VALUES (p_ctx, p_ver, p_step, coalesce(nullif(current_setting('dbmod.rehearsal', true), ''), 'unlabelled'));",
        "  ELSE",
        f"    UPDATE {mapsch}.run_log SET finished_at = clock_timestamp()",
        f"    WHERE id = (SELECT max(id) FROM {mapsch}.run_log WHERE context = p_ctx AND step = p_step AND finished_at IS NULL);",
        "  END IF;",
        "END $f$;",
        f"-- the id maps hold legacy keys (which can be personal data): only the migration role should read them",
        f"REVOKE ALL ON SCHEMA {mapsch} FROM PUBLIC;",
    ]


def loose(t):
    """Catalog type for a foreign column, without precision or length: if the catalog is older than the database
    (a column widened since), a numeric(12,2) foreign column would silently round 12.345. The target's own types
    still enforce precision on load, where a problem fails loudly in precheck."""
    t = re.sub(r"^\s*(numeric|decimal)\s*\(.*\)\s*$", "numeric", t, flags=re.I)
    return re.sub(r"^\s*(character varying|varchar)\s*\(\s*\d+\s*\)\s*$", r"\1", t, flags=re.I)


def foreign_tables(cat, mp, foreign, alias_of, pii, mode):
    """CREATE FOREIGN TABLE with only the legacy columns the mapping uses (v2.0), or IMPORT FOREIGN SCHEMA (mode 'all').

    A column is 'used' when its name appears anywhere in the mapping's SQL (transforms, filters, joins, keys, lookups,
    reconcile_raw, custom selects, invariants), or it is in the table's primary key. Over-inclusive on purpose: a column
    is only left out when nothing could reference it. Returns (sql lines, [(table.column, pii class)] left out).
    """
    def strip(o):
        if isinstance(o, dict):
            return {k: strip(v) for k, v in o.items() if k not in ("notes", "reason", "decision", "retired", "grain")}
        if isinstance(o, list):
            return [strip(v) for v in o]
        return o
    corpus = str(strip(mp)).lower()
    lines, left_out = [], []
    for s, ts in sorted(foreign.items()):
        alias = alias_of(s.lower())
        lines.append(f"CREATE SCHEMA IF NOT EXISTS {alias};")
        lines += [f"DROP FOREIGN TABLE IF EXISTS {alias}.{qi(t)};" for t in sorted(ts)]
        if mode == "all":
            lines.append(f"IMPORT FOREIGN SCHEMA {qi(s)} LIMIT TO ({', '.join(qi(t) for t in sorted(ts))}) FROM SERVER legacy_server INTO {alias};")
            continue
        for t in sorted(ts):
            lt = cat["tables"][f"{s.lower()}.{t.lower()}"]
            pk = {c.lower() for c in lt.get("primary_key") or []}
            cols, out = [], []
            for c in lt["columns"]:
                n = c["name"].lower()
                if n in pk or re.search(r"(?<![a-z0-9_])" + re.escape(n) + r"(?![a-z0-9_])", corpus):
                    cols.append(f"  {qi(c['name'])} {loose(c.get('data_type') or c.get('type') or 'text')}")
                else:
                    out.append(c["name"])
            for n in out:
                left_out.append((f"{lt['name']}.{n}", pii.get(f"{lt['schema'].lower()}.{lt['name'].lower()}.{n.lower()}")))
            note = f"  -- not imported (unused by the mapping): {', '.join(out)}" if out else ""
            lines.append(f"CREATE FOREIGN TABLE {alias}.{qi(t)} (\n" + ",\n".join(cols) + "\n) SERVER legacy_server "
                         f"OPTIONS (schema_name {lit(lt['schema'])}, table_name {lit(lt['name'])});" + ("\n" + note if note else ""))
    return lines, left_out


def write_all(out, hdr, ctx, ver, sch, mapsch, LOADT, IDM, tables, std, root, model, pii_keys):
    dm = std.get("data_migration") or {}
    sec = std.get("security") or {}
    batch = int(dm.get("batch_size", 50000))
    window = dm.get("cutover_window_minutes")
    files = {}

    # ---- 03_load_batched.sql: commits per batch, resumes where it stopped
    B = [hdr, f"-- Batched, resumable alternative to 03_load.sql for large tables: {batch} rows per batch (standards data_migration.batch_size).",
         "-- Each batch commits; progress is kept in migration_map.load_progress, so after a failure fix the cause and run the file again:",
         "-- finished tables and batches are skipped. Run with psql (autocommit), NOT inside BEGIN. PostgreSQL 11+.",
         "-- To start over: TRUNCATE the target tables and DELETE FROM migration_map.load_progress WHERE context = '" + ctx + "'.",
         log(mapsch, ctx, ver, "03_load_batched", "start")]
    for L in LOADT:
        cols = ", ".join(L["sel_cols"])
        sel = ",\n         ".join(L["sel_exprs"])
        tbl = lit(L["tn"])
        if L["map"]:
            pk = qi(L["ipk"])
            cond = (L["where"] + " AND" if L["where"] else "WHERE") + f" m0.new_id > v_lo AND m0.new_id <= v_hi AND NOT EXISTS (SELECT 1 FROM {L['target']} x WHERE x.{pk} = m0.new_id)"
            B.append(f"""-- {sch}.{L['tn']}
DO $b$ DECLARE v_lo bigint; v_hi bigint; v_max bigint; v_n bigint; BEGIN
  SELECT coalesce(min(new_id) - 1, 0), coalesce(max(new_id), 0) INTO v_lo, v_max FROM {L['map']};
  SELECT greatest(v_lo, coalesce(max(last_new_id), v_lo)) INTO v_lo FROM {mapsch}.load_progress WHERE context = {lit(ctx)} AND tbl = {tbl};
  WHILE v_lo < v_max LOOP
    v_hi := v_lo + {batch};
    INSERT INTO {L['target']} ({cols}) OVERRIDING SYSTEM VALUE
    SELECT {sel}
    {L['src_from']}
    {cond};
    GET DIAGNOSTICS v_n = ROW_COUNT;
    INSERT INTO {mapsch}.load_progress (context, tbl, last_new_id, rows, updated_at) VALUES ({lit(ctx)}, {tbl}, v_hi, v_n, now())
    ON CONFLICT (context, tbl) DO UPDATE SET last_new_id = EXCLUDED.last_new_id, rows = {mapsch}.load_progress.rows + EXCLUDED.rows, updated_at = now();
    COMMIT;
    v_lo := v_hi;
  END LOOP;
END $b$;""")
        else:
            B.append(f"""-- {sch}.{L['tn']} (no id map: loaded in one statement, skipped if the table already has rows)
DO $b$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM {L['target']}) THEN
    INSERT INTO {L['target']} ({cols})
    SELECT {sel}
    {L['src_from']}
    {L['where']};
  END IF;
  COMMIT;
END $b$;""")
    B.append(log(mapsch, ctx, ver, "03_load_batched", "end"))
    files["03_load_batched.sql"] = "\n".join(B)

    # ---- 06_delta.sql: catch up with legacy changes made after the load (run in the freeze window, then reconcile)
    D = [hdr, "-- Delta: rows added or changed in legacy since the load. Run after 03 (and again during the cutover freeze), then 03b and 04.",
         "-- New legacy keys get ids (same statements as 01), new rows are inserted, changed rows are updated (only where a value differs,",
         "-- or only rows past the change_column watermark when the mapping names one). Rows DELETED in legacy are reported, never deleted:",
         "-- deciding what a deletion means is the business's call (archive, soft-delete, or delete with an ADR).",
         log(mapsch, ctx, ver, "06_delta", "start"),
         "CREATE TEMP TABLE IF NOT EXISTS delta_report (seq int, tbl text, inserted bigint, updated bigint, deleted_in_legacy bigint, examples text, note text);",
         "TRUNCATE delta_report;", "BEGIN;", "\n".join(IDM)]
    for i, L in enumerate(LOADT, 1):
        tbl = lit(L["tn"])
        if not L["map"]:
            D.append(f"INSERT INTO delta_report VALUES ({i}, {tbl}, NULL, NULL, NULL, NULL, 'no legacy key / id map: delta not possible, reload the table');")
            continue
        pk = qi(L["ipk"])
        rest = [c for c in L["sel_cols"] if c != pk]
        proj = ("SELECT " + ", ".join(f"{e} AS {c}" for e, c in zip(L["sel_exprs"], L["sel_cols"])) + f" {L['src_from']} {L['where']}")
        wm = ""
        if L.get("change_column"):
            wm = (f" AND {L['change_column']} > coalesce((SELECT last_change FROM {mapsch}.delta_watermark WHERE context = {lit(ctx)} "
                  f"AND tbl = {tbl}), '-infinity'::timestamptz)")
            proj_w = proj + ((" AND" if L["where"] else " WHERE") + wm[4:])
        else:
            proj_w = proj
        ins_cond = (L["where"] + " AND" if L["where"] else "WHERE") + f" NOT EXISTS (SELECT 1 FROM {L['target']} x WHERE x.{pk} = m0.new_id)"
        keysel = f"SELECT {L['kx']} AS k {L['base_from']} {L['where']}"
        upd = (f"UPDATE {L['target']} t SET ({', '.join(rest)}) = ROW({', '.join('s.' + c for c in rest)}) FROM ({proj_w}) s "
               f"WHERE t.{pk} = s.{pk} AND ROW({', '.join('t.' + c for c in rest)}) IS DISTINCT FROM ROW({', '.join('s.' + c for c in rest)});") if rest else "v_u := 0;"
        D.append(f"""-- {sch}.{L['tn']}
DO $d$ DECLARE v_i bigint := 0; v_u bigint := 0; v_d bigint; v_ex text; BEGIN
  INSERT INTO {L['target']} ({', '.join(L['sel_cols'])}) OVERRIDING SYSTEM VALUE
  SELECT {', '.join(L['sel_exprs'])}
  {L['src_from']}
  {ins_cond};
  GET DIAGNOSTICS v_i = ROW_COUNT;
  {upd}
  GET DIAGNOSTICS v_u = ROW_COUNT;
  SELECT count(*), array_to_string((array_agg(m.legacy_key ORDER BY m.legacy_key))[1:5], ', ') INTO v_d, v_ex
  FROM {L['map']} m WHERE NOT EXISTS (SELECT 1 FROM ({keysel}) s WHERE s.k = m.legacy_key);
  INSERT INTO delta_report VALUES ({i}, {tbl}, v_i, v_u, v_d, v_ex,
    CASE WHEN v_d > 0 THEN 'rows gone from legacy are still in the target: decide (archive / soft-delete / delete + ADR)' END);
END $d$;""")
        if L.get("change_column"):
            D.append(f"INSERT INTO {mapsch}.delta_watermark (context, tbl, last_change) SELECT {lit(ctx)}, {tbl}, max({L['change_column']}) "
                     f"{L['base_from']} {L['where']} ON CONFLICT (context, tbl) DO UPDATE SET last_change = greatest({mapsch}.delta_watermark.last_change, EXCLUDED.last_change);")
    D += ["COMMIT;", log(mapsch, ctx, ver, "06_delta", "end"),
          "SELECT tbl, inserted, updated, deleted_in_legacy, examples, note FROM delta_report ORDER BY seq;"]
    files["06_delta.sql"] = "\n".join(D)

    # ---- 07_timings.sql: how long each step took, per rehearsal, against the cutover window
    files["07_timings.sql"] = hdr + f"""-- Step timings from migration_map.run_log, per rehearsal (label one with: SET dbmod.rehearsal = 'R2';).
-- Cutover window: {str(window) + ' minutes (standards data_migration.cutover_window_minutes)' if window else 'not set (standards data_migration.cutover_window_minutes)'}.
SELECT rehearsal, step, to_char(started_at, 'YYYY-MM-DD HH24:MI') AS started,
       CASE WHEN finished_at IS NULL THEN 'unfinished' ELSE round(extract(epoch FROM finished_at - started_at)::numeric / 60, 1)::text END AS minutes
FROM {mapsch}.run_log WHERE context = {lit(ctx)} ORDER BY rehearsal, started_at;
SELECT rehearsal, round(sum(extract(epoch FROM finished_at - started_at))::numeric / 60, 1) AS total_minutes,
       count(*) FILTER (WHERE finished_at IS NULL) AS unfinished_steps,
       {('CASE WHEN sum(extract(epoch FROM finished_at - started_at)) / 60 <= ' + str(window) + " THEN 'fits the window' ELSE 'OVER the window' END") if window else "'no window set'"} AS against_window
FROM {mapsch}.run_log WHERE context = {lit(ctx)} GROUP BY rehearsal ORDER BY min(started_at);
"""

    loaded = [L["target"] for L in LOADT]
    maps = sorted({L["map"] for L in LOADT if L["map"]})
    # ---- 99_rollback.sql: empty this context's loaded tables (legacy is untouched: it was only read)
    files["99_rollback.sql"] = hdr + f"""-- ROLLBACK of this context's data load. Legacy was only read, so going back means: point the applications at legacy
-- again (see CUTOVER.md) and empty what was loaded here, so a later attempt starts clean.
-- Guarded: run in a session where you first SET dbmod.confirm_rollback = '{ctx}';
-- No CASCADE: if another context already references these rows, this stops instead of emptying that context too.
BEGIN;
DO $g$ BEGIN
  IF coalesce(current_setting('dbmod.confirm_rollback', true), '') <> {lit(ctx)} THEN
    RAISE EXCEPTION 'refusing to roll back {ctx}: SET dbmod.confirm_rollback = ''{ctx}'' first';
  END IF;
END $g$;
TRUNCATE {', '.join(reversed(loaded))};
{chr(10).join(f'TRUNCATE {m};' for m in maps)}
DELETE FROM {mapsch}.corrections WHERE target_table LIKE {lit(sch + '.%')};
DELETE FROM {mapsch}.load_progress WHERE context = {lit(ctx)};
DELETE FROM {mapsch}.delta_watermark WHERE context = {lit(ctx)};
COMMIT;
""" if loaded else hdr + "-- nothing loaded in this context\n"

    # ---- 98_purge_id_maps.sql: after go-live and the retention period, the legacy keys go
    pk_note = ("The legacy keys of this context include personal data: " + ", ".join(pii_keys) + ". Purge them as soon as the retention period allows."
               if pii_keys else "The legacy keys here are not classified as personal data, but they still link the new data to legacy.")
    files["98_purge_id_maps.sql"] = hdr + f"""-- PURGE the id maps after go-live, once rollback is no longer an option and the agreed retention period has passed.
-- {pk_note}
-- After this, reconcile per row and the delta load no longer work for this context: run them first, keep the signed 05_signoff.md.
-- Guarded: SET dbmod.confirm_purge = '{ctx}'; first.
BEGIN;
DO $g$ BEGIN
  IF coalesce(current_setting('dbmod.confirm_purge', true), '') <> {lit(ctx)} THEN
    RAISE EXCEPTION 'refusing to purge the {ctx} id maps: SET dbmod.confirm_purge = ''{ctx}'' first';
  END IF;
END $g$;
{chr(10).join(f'DROP TABLE IF EXISTS {m};' for m in maps)}
COMMIT;
"""

    # ---- 91_grants.sql: least privilege from the model (PII columns kept from the read-only role)
    app = sec.get("app_role") or f"{ctx}_app"
    ro = sec.get("readonly_role") or "reporting_ro"
    G = [hdr, f"-- Grants for the {ctx} context. Roles are created NOLOGIN if missing; grant them to real users or services.",
         f"-- {app}: read/write for the application. {ro}: read-only"
         + (", without personal or special-category columns (column-level grants)." if sec.get("readonly_excludes_pii", True) else "."),
         "BEGIN;"]
    for r in (app, ro):
        G.append(f"DO $r$ BEGIN CREATE ROLE {qi(r)} NOLOGIN; EXCEPTION WHEN duplicate_object THEN NULL; END $r$;")
    G += [f"REVOKE ALL ON ALL TABLES IN SCHEMA {qi(sch)} FROM PUBLIC;", f"GRANT USAGE ON SCHEMA {qi(sch)} TO {qi(app)}, {qi(ro)};",
          f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {qi(sch)} TO {qi(app)};",
          f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {qi(sch)} TO {qi(app)};"]
    hidden = []
    for t in model["tables"]:
        cols = [c for c in t["columns"] if not (sec.get("readonly_excludes_pii", True) and c.get("pii", "none") in ("personal", "special_category", "credential"))]
        hid = [c["name"] for c in t["columns"] if c not in cols]
        hidden += [f"{t['name']}.{h}" for h in hid]
        G.append(f"GRANT SELECT ({', '.join(qi(c['name']) for c in cols)}) ON {qi(sch)}.{qi(t['name'])} TO {qi(ro)};"
                 + (f"  -- not for {ro}: {', '.join(hid)}" if hid else ""))
    G.append("COMMIT;")
    files["91_grants.sql"] = "\n".join(G) + "\n"

    # ---- 92_mask_test_copy.sql: personal data replaced in a NON-production copy
    M = [hdr, "-- Mask personal data in a TEST copy of the new database (never production). Deterministic, keyed on the primary key,",
         "-- so unique constraints and joins still work. Guarded: SET dbmod.environment = 'test'; first.",
         "BEGIN;",
         "DO $g$ BEGIN",
         "  IF coalesce(current_setting('dbmod.environment', true), '') NOT IN ('test', 'dev', 'staging') THEN",
         "    RAISE EXCEPTION 'refusing to mask: SET dbmod.environment = ''test'' in a test copy first';",
         "  END IF;",
         "END $g$;"]
    masked = 0
    for t in model["tables"]:
        pk = (t.get("primary_key") or [None])[0]
        sets = []
        for c in t["columns"]:
            if c.get("pii", "none") not in ("personal", "special_category", "credential", "financial") or c["name"] == pk:
                continue
            fam, toks = d.type_family(c["type"]), set(d.tokens(c["name"]))
            if fam == "str":
                if "email" in toks:
                    v = f"'user' || {qi(pk)} || '@example.invalid'" if pk else "'masked@example.invalid'"
                elif toks & {"phone", "tel", "mobile", "fax"}:
                    v = "'+440000000000'"
                else:
                    v = f"'masked-' || {qi(pk)}" if pk else "'masked'"
                ln = re.search(r"\((\d+)\)", c["type"])
                v = f"left({v}, {ln.group(1)})" if ln else v
            elif fam in ("date", "ts", "tstz"):
                v = f"date_trunc('year', {qi(c['name'])})"
            elif fam in ("int", "num", "float"):
                if toks & {"amount", "limit", "balance", "amt", "total", "price"}:
                    continue   # amounts stay: test data needs realistic money; numeric identifiers are zeroed
                v = "0"
            else:
                v = "NULL" if c.get("nullable", True) else None
                if v is None:
                    continue
            sets.append(f"{qi(c['name'])} = {('CASE WHEN ' + qi(c['name']) + ' IS NULL THEN NULL ELSE ' + v + ' END') if c.get('nullable', True) else v}")
        if sets:
            masked += len(sets)
            M.append(f"UPDATE {qi(sch)}.{qi(t['name'])} SET {', '.join(sets)};")
    M.append("COMMIT;")
    files["92_mask_test_copy.sql"] = "\n".join(M) + "\n" if masked else hdr + "-- no personal data columns in this context's model\n"

    for f, txt in files.items():
        d.write_text(os.path.join(out, f), txt if txt.startswith(hdr) else hdr + txt)
    return {"hidden_from_readonly": hidden, "masked_columns": masked}


def runbook(ctx, ver, sch, deps, window, gates, left_out):
    """CUTOVER.md: the weekend, step by step, with the go/no-go list."""
    w = f"{window} minutes" if window else "not set: agree one and put it in standards data_migration.cutover_window_minutes"
    L = [f"# Cutover runbook: {ctx} (model v{ver})", "",
         "Fill in names and times, rehearse at least twice on a copy of production, and keep this file with the signed `05_signoff.md`.", "",
         f"- Cutover window: {w}",
         "- Rehearsals: label each one (`SET dbmod.rehearsal = 'R1';` in the session) and compare timings with `07_timings.sql`",
         "- Depends on: " + (", ".join(deps) + " (load them first)" if deps else "no other context"), "",
         "## Go / no-go", "",
         "`cutover_check.py --context " + ctx + "` checks the items it can read from `.dbmod` and prints GO or NO-GO. The rest are confirmed by people.", ""]
    L += [f"- [ ] {g}" for g in gates]
    L += ["", "## Timeline", "",
          "| When | Step | Who | Done |", "|---|---|---|---|",
          "| T-14d | Rehearsal R1 on a production copy: 00, 01, 02 (empty), 03 or 03_load_batched, 03b, 04 all OK, timings recorded | | |",
          "| T-7d | Rehearsal R2: same, plus 06_delta after simulated changes; rollback (99) tested; timings within the window | | |",
          "| T-2d | Go/no-go meeting: `cutover_check.py`, signed reconcile from R2, rollback owner named | | |",
          "| T-0 | Freeze legacy writes (applications read-only or down) | | |",
          "| T-0 | 06_delta.sql to catch up; 03b_corrections.sql; 04_reconcile.sql: every row OK or explained | | |",
          "| T-0 | Data owner signs 05_signoff.md; switch applications and downstream consumers to the new database | | |",
          "| T+1d | Hypercare: daily reconcile of new activity against expectations; keep legacy read-only | | |",
          "| T+N | After the retention period: 98_purge_id_maps.sql; retire legacy | | |", "",
          "## Rollback", "",
          "Decide the rollback deadline in advance (the point after which new data exists only in the new system).",
          "Before it: switch applications back to legacy (it was only read, so it is unchanged), then empty this context with",
          f"`SET dbmod.confirm_rollback = '{ctx}';` and `99_rollback.sql`. After it: fix forward.", "",
          "## Security", "",
          "- `91_grants.sql`: application and read-only roles; the read-only role does not see personal columns",
          "- `92_mask_test_copy.sql`: masks personal data in test copies (refuses unless `dbmod.environment` is test/dev/staging)",
          "- `98_purge_id_maps.sql`: removes the legacy keys after the retention period"]
    if left_out:
        pii_out = [f"{c} ({p})" for c, p in left_out if p]
        L += [f"- The legacy import (00) only brings the {ctx} mapping's columns across. Left out: {len(left_out)} column(s)"
              + (f", including personal or payment data: {', '.join(pii_out)}" if pii_out else "")]
    return "\n".join(L) + "\n"
