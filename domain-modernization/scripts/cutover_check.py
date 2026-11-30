#!/usr/bin/env python3
"""Go / no-go for a context's cutover, from what .dbmod knows. Exit 0 = GO on everything it can check.

Checks (each one names how to fix it):
  - the model is accepted (with its approvals and business gate, see accept_model.py)
  - no open SME questions on the context's legacy tables, no overdue waivers
  - every legacy trigger/procedure/job/view and downstream consumer on those tables has a decision (inventory.py)
  - the latest data migration for the model exists and its 05_signoff.md is signed ("- [x] Reconcile accepted")
  - CUTOVER.md exists (the runbook)
It cannot see the databases: rehearsal timings, an empty precheck, rollback tested and grants applied are listed
for the go/no-go meeting to confirm by people.

  cutover_check.py --context billing [--root R] [--json]
"""
import argparse
import json
import os
import re
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _dbmod as d  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root")
    ap.add_argument("--context", required=True)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    root = d.find_root(a.root)
    ctx = a.context
    m = d.load_model(root, ctx)
    mp = d.load_json(d.mem(root, "mapping", f"{ctx}.json"), default={})
    res = []

    def check(ok, what, fix):
        res.append({"ok": bool(ok), "check": what, "fix": None if ok else fix})

    check(m.get("status") == "accepted", f"model v{m.get('version')} accepted (status: {m.get('status')})",
          f"accept_model.py --context {ctx} --approved-by \"Name:role\" ...")
    tables = d.context_legacy_tables(root, m, mp)
    qs = [q for q in d.load_sme(root)["questions"] if not q.get("tables") or set(q["tables"]) & tables]
    open_q = [q["id"] for q in qs if q["status"] == "open"]
    overdue = [q["id"] for q in qs if q["status"] == "waived" and q.get("review_by") and q["review_by"] < d.today_iso()]
    check(not open_q, "no open SME questions on its legacy tables" + (f" ({', '.join(open_q)} open)" if open_q else ""),
          "get the business's answers: review.py sme answer ...")
    check(not overdue, "no overdue waivers" + (f" ({', '.join(overdue)})" if overdue else ""), "review.py sme answer / sme review")
    inv = d.inventory_open_for(root, tables)
    check(not inv, "legacy logic and downstream consumers on its tables all have a decision"
          + (f" ({', '.join(i['id'] + ' ' + i['kind'] + ' ' + repr(i['name']) for i in inv)} undecided)" if inv else ""),
          "inventory.py decide <id> --decision ... --by \"Name:role\"")
    base = os.path.join(root, (d.load_standards(root).get("data_migration") or {}).get("location", "db/data-migration"), ctx)
    vdir = os.path.join(base, f"v{int(m.get('version', 0)):03d}")
    check(os.path.isdir(vdir), f"data migration generated for model v{m.get('version')} ({os.path.relpath(vdir, root)})",
          f"generate_data_migration.py --context {ctx}")
    so = os.path.join(vdir, "05_signoff.md")
    signed = os.path.exists(so) and re.search(r"^- \[[xX]\] Reconcile accepted", open(so, encoding="utf-8").read(), re.M)
    check(signed, "reconcile signed off by the data owner (05_signoff.md)",
          "run 04_reconcile.sql on the final load, paste the output, tick '- [x] Reconcile accepted' with name and date")
    check(os.path.exists(os.path.join(vdir, "CUTOVER.md")), "cutover runbook present (CUTOVER.md)", f"generate_data_migration.py --context {ctx}")
    manual = ["02_precheck.sql returns no rows on the production copy", "two rehearsals done; 07_timings.sql within the cutover window",
              "99_rollback.sql rehearsed; rollback deadline and owner agreed", "91_grants.sql applied; test copies masked (92)",
              "downstream consumers ready to switch at T-0", "date for 98_purge_id_maps.sql agreed"]
    go = all(r["ok"] for r in res)
    if a.json:
        print(json.dumps({"context": ctx, "go": go, "checks": res, "confirm_in_meeting": manual}, indent=2))
    else:
        print(f"Cutover go/no-go: {ctx} (model v{m.get('version')})")
        for r in res:
            print(f"  [{'x' if r['ok'] else ' '}] {r['check']}" + ("" if r["ok"] else f"\n        fix: {r['fix']}"))
        print("  confirm in the go/no-go meeting (not visible to .dbmod):")
        for x in manual:
            print(f"  [?] {x}")
        print("GO (on everything .dbmod can check)" if go else f"NO-GO: {sum(1 for r in res if not r['ok'])} item(s) to fix")
    sys.exit(0 if go else 1)


if __name__ == "__main__":
    main()
