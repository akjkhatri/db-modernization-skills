#!/usr/bin/env python3
"""Register what lives AROUND the legacy tables: business logic in the database, and the systems that read them.

A schema can be redesigned perfectly and still break the business, because:
  - logic lives in the database: triggers, procedures, functions, scheduled jobs and views compute balances,
    change statuses and enforce rules. If nobody lists them, the new system silently loses those rules;
  - other systems read the legacy tables: reports, finance feeds, partner extracts, BI, APIs. If nobody lists
    them, they break on cutover day.

Every item gets a decision before its tables' context can be accepted and before cutover (go/no-go):
  logic     (trigger, procedure, function, job, view):          move-to-app | keep-in-db | replace | retire
  consumers (report, feed, extract, api, bi, application, other): repoint | compat-view | rebuild | retire

  inventory.py plan                               writes .dbmod/legacy/inventory/extract_logic.sql: lists triggers,
                                                  functions/procedures, views and pg_cron jobs with the tables they touch
                                                  (PostgreSQL; read-only). Run it against legacy, then:
  inventory.py ingest --file logic.csv            adds what it found, undecided (re-ingest keeps decisions)
  inventory.py add --kind feed --name "GL export" --tables public.inv_hdr,public.pymt --owner "Finance ops"
                   [--description "..."]          consumers are not in the database: the business lists them
  inventory.py decide INV-0003 --decision repoint --by "Name:role" --note "..." [--context billing] [--adr ADR-0009]
  inventory.py list [--kind logic|consumer] [--open]
"""
import argparse
import csv
import os
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _dbmod as d  # noqa: E402

PATH = ("legacy", "inventory.json")


def save(root, inv):
    d.save_json(d.mem(root, *PATH), inv)


def next_id(inv):
    return f"INV-{max([int(i['id'].split('-')[1]) for i in inv['items']] + [0]) + 1:04d}"


def known_tables(root, names):
    cat = d.load_catalog(root)["tables"]
    out = []
    for n in names:
        n = n.strip().lower()
        if not n:
            continue
        if n in cat:
            out.append(n)
            continue
        hits = [k for k in cat if k.split(".", 1)[1] == n]
        if len(hits) != 1:
            d.die(f"unknown legacy table {n!r}" + (f" (ambiguous: {', '.join(hits)})" if hits else ""))
        out.append(hits[0])
    return sorted(set(out))


PLAN_SQL = r"""-- Business logic inside the legacy database, with the tables each piece touches. Read-only. PostgreSQL.
-- Run: psql "<legacy connection>" -q --csv -f extract_logic.sql > logic.csv     then: inventory.py ingest --file logic.csv
WITH tabs AS (
  SELECT c.oid, n.nspname || '.' || c.relname AS name, c.relname
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE c.relkind IN ('r', 'p', 'v', 'm') AND n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg_toast%'
), items AS (
  SELECT 'trigger' AS kind, n.nspname || '.' || t.tgname || ' ON ' || c.relname AS name,
         n.nspname || '.' || c.relname AS tables, left(pg_get_triggerdef(t.oid), 300) AS definition
  FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE NOT t.tgisinternal
  UNION ALL
  SELECT CASE p.prokind WHEN 'p' THEN 'procedure' ELSE 'function' END, n.nspname || '.' || p.proname,
         (SELECT string_agg(DISTINCT tb.name, ',') FROM tabs tb WHERE p.prosrc ~* ('\m' || tb.relname || '\M')),
         left(regexp_replace(p.prosrc, '\s+', ' ', 'g'), 300)
  FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
  WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND p.prokind IN ('f', 'p') AND p.prolang <> 13
    AND NOT EXISTS (SELECT 1 FROM pg_depend dep WHERE dep.objid = p.oid AND dep.deptype = 'e')
  UNION ALL
  SELECT 'view', n.nspname || '.' || v.relname,
         (SELECT string_agg(DISTINCT tn.nspname || '.' || tc.relname, ',')
            FROM pg_rewrite r JOIN pg_depend dp ON dp.objid = r.oid JOIN pg_class tc ON tc.oid = dp.refobjid
            JOIN pg_namespace tn ON tn.oid = tc.relnamespace WHERE r.ev_class = v.oid AND tc.oid <> v.oid AND tc.relkind IN ('r', 'p')),
         left(regexp_replace(pg_get_viewdef(v.oid), '\s+', ' ', 'g'), 300)
  FROM pg_class v JOIN pg_namespace n ON n.oid = v.relnamespace
  WHERE v.relkind IN ('v', 'm') AND n.nspname NOT IN ('pg_catalog', 'information_schema')
)
SELECT kind, name, coalesce(tables, '') AS tables, definition FROM items ORDER BY kind, name;
-- Scheduled jobs: pg_cron (SELECT jobname, schedule, command FROM cron.job), OS cron, or an external scheduler.
-- Add them with: inventory.py add --kind job --name "..." --tables ... (they are not visible in this query)
"""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("plan")
    g = sub.add_parser("ingest")
    g.add_argument("--file", required=True)
    a_ = sub.add_parser("add")
    a_.add_argument("--kind", required=True, choices=d.LOGIC_KINDS + d.CONSUMER_KINDS)
    a_.add_argument("--name", required=True)
    a_.add_argument("--tables", required=True, help="comma-separated legacy tables (schema.table or table)")
    a_.add_argument("--owner")
    a_.add_argument("--description")
    de = sub.add_parser("decide")
    de.add_argument("id")
    de.add_argument("--decision", required=True, choices=d.LOGIC_DECISIONS + d.CONSUMER_DECISIONS)
    de.add_argument("--by", required=True, help='"Name:role"')
    de.add_argument("--note", required=True)
    de.add_argument("--context")
    de.add_argument("--adr")
    ls = sub.add_parser("list")
    ls.add_argument("--kind", choices=["logic", "consumer"])
    ls.add_argument("--open", action="store_true")
    a = ap.parse_args()
    root = d.find_root(a.root)
    inv = d.load_inventory(root)

    if a.cmd == "plan":
        os.makedirs(d.mem(root, "legacy", "inventory"), exist_ok=True)
        p = d.mem(root, "legacy", "inventory", "extract_logic.sql")
        d.write_text(p, PLAN_SQL)
        print(f"wrote {os.path.relpath(p, root)}. Run it against legacy (read-only):")
        print(f'  psql "<legacy connection>" -q --csv -f {os.path.relpath(p, root)} > .dbmod/legacy/inventory/logic.csv')
        print("  inventory.py ingest --file .dbmod/legacy/inventory/logic.csv")
        print("Consumers (reports, feeds, extracts, BI, APIs) are not in the database: list them with the business (inventory.py add).")
        return

    if a.cmd == "ingest":
        cat = d.load_catalog(root)["tables"]
        rows = list(csv.DictReader(open(a.file, encoding="utf-8")))
        by = {(i["kind"], i["name"]): i for i in inv["items"]}
        added = updated = 0
        for r in rows:
            tabs = sorted({t.strip().lower() for t in (r.get("tables") or "").split(",") if t.strip().lower() in cat})
            k = (r["kind"], r["name"])
            if k in by:
                by[k].update(tables=tabs, definition=r.get("definition"))
                updated += 1
                continue
            it = {"id": next_id(inv), "kind": r["kind"], "name": r["name"], "tables": tabs, "definition": r.get("definition"),
                  "source": "extract_logic.sql", "found_at": d.now_iso()}
            inv["items"].append(it)
            by[k] = it
            added += 1
        save(root, inv)
        d.journal(root, "legacy-assessment", "inventory-ingest", f"{added} new, {updated} updated from {os.path.basename(a.file)}")
        print(f"inventory: {added} new item(s), {updated} updated, {sum(1 for i in inv['items'] if not i.get('decision'))} without a decision")
        return

    if a.cmd == "add":
        if any(i["kind"] == a.kind and i["name"] == a.name for i in inv["items"]):
            d.die(f"{a.kind} {a.name!r} is already in the inventory")
        it = {"id": next_id(inv), "kind": a.kind, "name": a.name, "tables": known_tables(root, a.tables.split(",")),
              "owner": a.owner, "description": a.description, "source": "added", "found_at": d.now_iso()}
        inv["items"].append(it)
        save(root, inv)
        d.journal(root, "legacy-assessment", "inventory-add", f"{it['id']} {a.kind} {a.name}")
        print(f"{it['id']}: {a.kind} {a.name} on {', '.join(it['tables'])} (needs a decision)")
        return

    if a.cmd == "decide":
        it = next((i for i in inv["items"] if i["id"] == a.id.upper()), None)
        if not it:
            d.die(f"{a.id} not found")
        allowed = d.LOGIC_DECISIONS if it["kind"] in d.LOGIC_KINDS else d.CONSUMER_DECISIONS
        if a.decision not in allowed:
            d.die(f"{it['kind']} items take one of: {', '.join(allowed)}")
        name, role = d.parse_approver(a.by)
        it.update(decision=a.decision, decided_by=f"{name} ({role or 'role not given'})", decided_at=d.now_iso(), note=a.note,
                  context=a.context, adr=a.adr.upper() if a.adr else None)
        save(root, inv)
        d.journal(root, "legacy-assessment", "inventory-decide", f"{it['id']} {it['kind']} {it['name']}: {a.decision}", by=a.by)
        print(f"{it['id']}: {it['kind']} {it['name']} -> {a.decision} ({name})")
        return

    items = inv["items"]
    if a.kind == "logic":
        items = [i for i in items if i["kind"] in d.LOGIC_KINDS]
    elif a.kind == "consumer":
        items = [i for i in items if i["kind"] in d.CONSUMER_KINDS]
    if a.open:
        items = [i for i in items if not i.get("decision")]
    for i in items:
        print(f"{i['id']}  {i['kind']:<10} {i['name'][:40]:<40} {','.join(t.split('.', 1)[1] for t in i.get('tables') or [])[:40]:<40} "
              f"{i.get('decision') or 'NO DECISION'}" + (f" ({i['decided_by']})" if i.get("decided_by") else ""))
    print(f"{len(items)} item(s); {sum(1 for i in items if not i.get('decision'))} without a decision")


if __name__ == "__main__":
    main()
