"""Shared helpers for the db-modernization skills (schema-memory, legacy-assessment,
domain-modernization).

An identical copy of this file ships in each skill's scripts/ folder so that every skill
stays standalone. If you change it, copy it to the other two skills
(tools/sync_common.py in the package root does that and checks they match).

Standard library only: these scripts must run on locked-down enterprise machines.
"""
from __future__ import annotations

import datetime as _dt
import glob
import json
import os
import re
import sys
import tempfile

sys.dont_write_bytecode = True   # never litter installed skill folders with __pycache__

MEMORY_DIR = ".dbmod"
SCHEMA_VERSION = "1.0"

# PostgreSQL reserved key words (SQL:2016 + PG specific) that cannot be used unquoted
# as identifiers, plus a few that are legal but cause pain in ORMs.
PG_RESERVED = set("""
all analyse analyze and any array as asc asymmetric authorization binary both case cast check
collate collation column concurrently constraint create cross current_catalog current_date
current_role current_schema current_time current_timestamp current_user default deferrable desc
distinct do else end except false fetch for foreign freeze from full grant group having ilike in
initially inner intersect into is isnull join lateral leading left like limit localtime
localtimestamp natural not notnull null offset on only or order outer overlaps placing primary
references returning right select session_user similar some symmetric system_user table
tablesample then to trailing true union unique user using variadic verbose when where window with
""".split())
PAINFUL_NAMES = {"type", "value", "key", "name", "data", "date", "time", "timestamp", "level",
                 "comment", "position", "order", "status"}

SNAKE_RE = re.compile(r"^[a-z][a-z0-9_]*$")


# --------------------------------------------------------------------------- basics
def now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def stamp() -> str:
    """UTC timestamp usable in a Flyway version: 20261112145501."""
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%d%H%M%S")


def die(msg: str, code: int = 2):
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(code)


def load_json(path, default=None):
    if not os.path.exists(path):
        if default is not None:
            return default
        die(f"missing file: {path}")
    with open(path, encoding="utf-8") as fh:
        try:
            return json.load(fh)
        except json.JSONDecodeError as exc:
            die(f"invalid JSON in {path}: {exc}")


def save_json(path, data):
    """Atomic write so an interrupted run never leaves half a memory file."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)
    os.chmod(path, 0o644)   # mkstemp creates 0600; memory files are shared through git


def write_text(path, text):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


# --------------------------------------------------------------------------- memory root
def find_root(explicit: str | None = None) -> str:
    """Return the directory that CONTAINS .dbmod/ (normally the application repo root).

    Order: --root argument, DBMOD_ROOT env var, then walk up from the cwd.
    """
    cands = []
    if explicit:
        cands.append(explicit)
    if os.environ.get("DBMOD_ROOT"):
        cands.append(os.environ["DBMOD_ROOT"])
    for c in cands:
        c = os.path.abspath(c)
        if os.path.basename(c) == MEMORY_DIR:
            c = os.path.dirname(c)
        if os.path.exists(os.path.join(c, MEMORY_DIR, "manifest.json")):
            return c
        die(f"no {MEMORY_DIR}/manifest.json under {c}. Run memory_init.py first.")
    cur = os.path.abspath(os.getcwd())
    while True:
        if os.path.exists(os.path.join(cur, MEMORY_DIR, "manifest.json")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            die("could not find .dbmod/ memory (walked up from cwd). "
                "Pass --root <repo> or run schema-memory/scripts/memory_init.py.")
        cur = parent


def mem(root: str, *parts) -> str:
    return os.path.join(root, MEMORY_DIR, *parts)


def load_manifest(root):
    return load_json(mem(root, "manifest.json"))


def save_manifest(root, manifest):
    manifest["updated_at"] = now_iso()
    save_json(mem(root, "manifest.json"), manifest)


def load_standards(root):
    return load_json(mem(root, "standards.json"))


def load_catalog(root, required=True):
    p = mem(root, "legacy", "catalog.json")
    if not os.path.exists(p):
        if required:
            die("legacy catalog not found. Run legacy-assessment first (ingest_catalog.py).")
        return None
    return load_json(p)


def load_domains(root):
    return load_json(mem(root, "legacy", "domains.json"), default={"domains": []})


def load_findings(root):
    return load_json(mem(root, "legacy", "findings.json"), default={"findings": []})


def context_dir(root, ctx):
    return mem(root, "target", "contexts", ctx)


def list_contexts(root):
    base = mem(root, "target", "contexts")
    if not os.path.isdir(base):
        return []
    return sorted(d for d in os.listdir(base) if os.path.exists(os.path.join(base, d, "model.json")))


def load_model(root, ctx):
    return load_json(os.path.join(context_dir(root, ctx), "model.json"))


def load_mapping(root, ctx):
    return load_json(mem(root, "mapping", f"{ctx}.json"),
                     default={"context": ctx, "table_mappings": [], "column_mappings": [], "retired": []})


def load_all_mappings(root):
    out = {}
    for p in sorted(glob.glob(mem(root, "mapping", "*.json"))):
        name = os.path.splitext(os.path.basename(p))[0]
        out[name] = load_json(p)
    return out


# --------------------------------------------------------------------------- journal
def journal(root, skill, action, summary, **details):
    """Append-only run log. Every script that changes memory calls this."""
    entry = {"at": now_iso(), "skill": skill, "action": action, "summary": summary}
    if details:
        entry["details"] = details
    os.makedirs(mem(root), exist_ok=True)
    with open(mem(root, "journal.jsonl"), "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    with open(mem(root, "changelog.md"), "a", encoding="utf-8", newline="\n") as fh:
        fh.write(f"- {entry['at'][:16].replace('T', ' ')} UTC · **{skill}/{action}** · {summary}\n")


# --------------------------------------------------------------------------- refs & names
def norm_ident(s: str) -> str:
    return (s or "").strip().strip('"').strip("`").strip("[]").strip()


def table_key(schema: str, table: str) -> str:
    return f"{norm_ident(schema) or 'public'}.{norm_ident(table)}".lower()


def split_ref(ref: str):
    """'schema.table.column' -> (schema, table, column). 2-part refs -> (schema, table, None)."""
    parts = [norm_ident(p) for p in ref.split(".")]
    if len(parts) == 3:
        return parts[0].lower(), parts[1].lower(), parts[2].lower()
    if len(parts) == 2:
        return parts[0].lower(), parts[1].lower(), None
    raise ValueError(f"bad reference '{ref}', expected schema.table[.column]")


def is_snake(name: str) -> bool:
    return bool(SNAKE_RE.match(name or ""))


def tokens(name: str):
    """Split identifiers like custOrderHdr / cust_order_hdr / CUST-ORDER into tokens."""
    name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name or "")
    return [t for t in re.split(r"[^A-Za-z0-9]+", name.lower()) if t]


def singular(word: str) -> str:
    w = word.lower()
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith(("ses", "xes", "ches", "shes")):
        return w[:-2]
    if w.endswith("s") and not w.endswith("ss") and len(w) > 3:
        return w[:-1]
    return w


def base_type(pg_type: str) -> str:
    t = (pg_type or "").lower().strip()
    t = re.sub(r"\(.*\)", "", t).strip()
    aliases = {
        "int": "integer", "int4": "integer", "int8": "bigint", "int2": "smallint",
        "serial": "integer", "serial4": "integer", "bigserial": "bigint", "serial8": "bigint",
        "smallserial": "smallint", "float8": "double precision", "float4": "real",
        "float": "double precision", "bool": "boolean", "varchar": "character varying",
        "char": "character", "bpchar": "character", "decimal": "numeric",
        "timestamptz": "timestamp with time zone", "timestamp": "timestamp without time zone",
        "timetz": "time with time zone", "time": "time without time zone",
    }
    t = aliases.get(t, t)
    if t.startswith("timestamp") and "with time zone" not in t:
        t = "timestamp without time zone" if "without" in t or t == "timestamp" else t
    return t


TYPE_FAMILY = {
    "smallint": "int", "integer": "int", "bigint": "int",
    "numeric": "num", "real": "float", "double precision": "float", "money": "money",
    "character varying": "str", "character": "str", "text": "str", "citext": "str",
    "uuid": "uuid", "boolean": "bool", "date": "date",
    "timestamp without time zone": "ts", "timestamp with time zone": "tstz",
    "json": "json", "jsonb": "json", "bytea": "bin",
    # other databases' catalogs (v2.0): SQL Server, Oracle, MySQL, DB2
    "varchar": "str", "nvarchar": "str", "char": "str", "nchar": "str", "varchar2": "str", "nvarchar2": "str",
    "clob": "str", "nclob": "str", "ntext": "str", "longtext": "str", "mediumtext": "str", "tinytext": "str",
    "int": "int", "tinyint": "int", "mediumint": "int", "decimal": "num", "number": "num", "smallmoney": "money",
    "float": "float", "binary_float": "float", "binary_double": "float", "double": "float",
    "datetime": "ts", "datetime2": "ts", "smalldatetime": "ts", "datetimeoffset": "tstz",
    "timestamp with local time zone": "tstz", "bit": "bool", "uniqueidentifier": "uuid",
    "blob": "bin", "varbinary": "bin", "binary": "bin", "image": "bin", "raw": "bin", "long raw": "bin",
}


def type_family(pg_type: str) -> str:
    return TYPE_FAMILY.get(base_type(pg_type), "other")


def md_table(headers, rows):
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    for r in rows:
        out.append("| " + " | ".join(str(c).replace("|", "\\|").replace("\n", " ") for c in r) + " |")
    return "\n".join(out)


# --------------------------------------------------------------------------- coverage
def legacy_table_domains(root):
    """legacy table key -> domain name (from legacy/domains.json)."""
    out = {}
    for d in load_domains(root).get("domains", []):
        for t in d.get("tables", []):
            out[t.lower()] = d["name"]
        for t in d.get("shared_tables", []):
            out.setdefault(t.lower(), d["name"])
    return out


def compute_coverage(root):
    """Disposition of every legacy column: mapped (accepted/proposed), retired, or pending.

    A legacy column is 'mapped' when any context's column_mappings lists it as a source,
    'retired' when a retired entry names it (or its whole table with '*'), else 'pending'.
    """
    cat = load_catalog(root, required=False)
    if not cat:
        return None
    mapped, retired = {}, {}
    for ctx, m in load_all_mappings(root).items():
        for cm in m.get("column_mappings", []):
            for s in cm.get("sources", []):
                mapped.setdefault(s.lower(), []).append((ctx, cm.get("status", "proposed")))
        for r in m.get("retired", []):
            retired[r["source"].lower()] = (ctx, r.get("reason", ""))
    dom = legacy_table_domains(root)
    per_dom, rows = {}, []
    totals = {"mapped_accepted": 0, "mapped_proposed": 0, "retired": 0, "pending": 0}
    for tkey, t in cat["tables"].items():
        d = dom.get(tkey, "(unassigned)")
        bucket = per_dom.setdefault(d, dict(totals, **{k: 0 for k in totals}))
        table_retired = f"{tkey}.*" in retired
        for c in t["columns"]:
            ref = f"{tkey}.{c['name'].lower()}"
            if ref in mapped:
                st = "mapped_accepted" if any(s == "accepted" for _, s in mapped[ref]) else "mapped_proposed"
            elif ref in retired or table_retired:
                st = "retired"
            else:
                st = "pending"
            bucket[st] += 1
            totals[st] += 1
            rows.append((ref, d, st))
    n = sum(totals.values()) or 1
    return {
        "totals": totals,
        "total_columns": sum(totals.values()),
        "percent_disposed": round(100.0 * (n - totals["pending"]) / n, 1),
        "percent_accepted": round(100.0 * (totals["mapped_accepted"] + totals["retired"]) / n, 1),
        "per_domain": per_dom,
        "columns": rows,
    }


# --- approvals and business gate (v1.1) -------------------------------------------------

def parse_approver(text: str):
    """'Jane Doe:data-owner' -> ('Jane Doe', 'data-owner'). A bare name has role None."""
    name, sep, role = text.rpartition(":") if ":" in text else (text, "", "")
    name, role = (name or text).strip(), role.strip().lower() or None
    if not name:
        die(f"approver '{text}' has no name (use \"Name:role\")")
    return name, role


def required_approval_roles(std, model):
    """Roles that must approve this model, from standards.approvals and the data it holds.
    Returns (roles, reasons) where reasons maps role -> why it is needed."""
    ap = std.get("approvals") or {}
    roles, why = [], {}

    def need(role, reason):
        if role not in roles:
            roles.append(role)
        why.setdefault(role, []).append(reason)

    for r in ap.get("required_roles", []):
        need(r, "required for every context")
    money_type = (std.get("types") or {}).get("money", "numeric(19,4)").replace(" ", "")
    pii_rules = ap.get("required_roles_when_pii", {})
    money_roles = ap.get("required_roles_when_money", [])
    for t in model.get("tables", []):
        for c in t.get("columns", []):
            ref = f"{t['name']}.{c['name']}"
            for r in pii_rules.get(c.get("pii", "none"), []):
                need(r, f"{c.get('pii')} data in {ref}")
            if money_roles and str(c.get("type", "")).replace(" ", "") == money_type:
                for r in money_roles:
                    need(r, f"money in {ref}")
    for r in why:
        why[r] = why[r][:1] + ([f"+{len(why[r]) - 1} more"] if len(why[r]) > 1 else [])
    return roles, why


def sme_path(root):
    return mem(root, "legacy", "sme_questions.json")


def load_sme(root):
    return load_json(sme_path(root), default={"questions": []})


SME_STATUSES = ("open", "answered", "waived", "resolved-by-review")


def sme_counts(qs):
    c = {k: sum(1 for q in qs if q["status"] == k) for k in SME_STATUSES}
    c["total"] = len(qs)
    return c


def save_sme(root, sme):
    """Save the SME questions and keep one dated snapshot of the counts per day (v1.4 trend)."""
    save_json(sme_path(root), sme)
    hp = mem(root, "legacy", "sme_history.json")
    h = load_json(hp, default={"snapshots": []})
    snap = {"date": today_iso(), **sme_counts(sme["questions"])}
    h["snapshots"] = [x for x in h["snapshots"] if x["date"] != snap["date"]] + [snap]
    h["snapshots"].sort(key=lambda x: x["date"])
    save_json(hp, h)


def sme_history(root):
    return load_json(mem(root, "legacy", "sme_history.json"), default={"snapshots": []})["snapshots"]


def gate_settings(root):
    """business_gate settings with v1.4 defaults (projects created earlier have no renewal keys)."""
    bg = dict((load_standards(root) or {}).get("business_gate") or {})
    bg.setdefault("waiver_review_days", 90)
    bg.setdefault("waiver_due_soon_days", 14)
    bg.setdefault("max_waiver_renewals", 2)
    bg.setdefault("renewal_roles_after_limit", ["data-owner"])
    return bg


def review_role(r):
    """Role of a waiver review entry (stored since v1.4; parsed from 'Name (role)' before that)."""
    if r.get("role"):
        return r["role"]
    by = r.get("by") or ""
    return by[by.rfind("(") + 1:-1] if by.endswith(")") and "(" in by else None


def first_review_date(q):
    """The review date a waiver was first given, before any renewal."""
    if q.get("first_review_by"):
        return q["first_review_by"]
    if (q.get("superseded_waiver") or {}).get("first_review_by"):
        return q["superseded_waiver"]["first_review_by"]
    revs = q.get("reviews") or []
    if revs and revs[0].get("previous_review_by"):
        return revs[0]["previous_review_by"]
    return q.get("review_by") or (q.get("superseded_waiver") or {}).get("review_by")


def waiver_engagement(root, today=None):
    """The reader's question: how many waivers are still open when the first ones come due?

    first_due: the earliest first review date of any waiver (current or since answered)
    state:     'none' (no waivers yet), 'upcoming' (first due date ahead: counts as of today),
               'recorded' (counts from the first snapshot on/after first_due), 'not-recorded'
    """
    today = today or today_iso()
    qs = load_sme(root)["questions"]
    dates = [first_review_date(q) for q in qs if q["status"] == "waived" or q.get("superseded_waiver")]
    dates = sorted(x for x in dates if x)
    if not dates:
        return {"state": "none"}
    first = dates[0]
    ever = sum(1 for q in qs if q["status"] == "waived" or q.get("superseded_waiver"))
    if first > today:
        c = sme_counts(qs)
        return {"state": "upcoming", "first_due": first, "waived": c["waived"], "ever_waived": ever, "counts": c}
    snap = next((x for x in sme_history(root) if x["date"] >= first), None)
    if not snap:
        return {"state": "not-recorded", "first_due": first, "ever_waived": ever}
    return {"state": "recorded", "first_due": first, "snapshot_date": snap["date"], "waived": snap["waived"],
            "open": snap["open"], "answered": snap["answered"], "ever_waived": ever, "counts": snap}


def context_legacy_tables(root, model, mapping):
    """Legacy tables a context draws from: its legacy domains plus every mapped source table."""
    dom_of = legacy_table_domains(root)
    doms = set(model.get("legacy_domains", []))
    tables = {t for t, dname in dom_of.items() if dname in doms}
    for e in mapping.get("table_mappings", []) + mapping.get("column_mappings", []):
        for s in e.get("sources", []):
            parts = s.lower().split(".")
            if len(parts) >= 2:
                tables.add(".".join(parts[:2]))
    return tables


# --- legacy logic and downstream consumers (v2.0) -------------------------------------------

LOGIC_KINDS = ("trigger", "procedure", "function", "job", "view")
CONSUMER_KINDS = ("report", "feed", "extract", "api", "bi", "application", "other")
LOGIC_DECISIONS = ("move-to-app", "keep-in-db", "replace", "retire")
CONSUMER_DECISIONS = ("repoint", "compat-view", "rebuild", "retire")


def load_inventory(root):
    return load_json(mem(root, "legacy", "inventory.json"), default={"items": []})


def inventory_open_for(root, tables):
    """Inventory items (legacy logic, downstream consumers) that touch these legacy tables and have no decision yet."""
    tables = {t.lower() for t in tables}
    return [it for it in load_inventory(root)["items"]
            if not it.get("decision") and (not it.get("tables") or {t.lower() for t in it["tables"]} & tables)]


# --- waiver tracking (v1.2) -------------------------------------------------------------

def today_iso():
    return now_iso()[:10]


def waiver_overview(root, today=None):
    """Exceptions to the business gate, as they stand today.

    waivers:   questions still waived, with review date, overdue / due-soon flags, renewal count
               against the limit (v1.4) and the accepted contexts that went through on them
    followups: questions the business has since answered whose waiver ADR is still in force
               (it should be superseded or rejected so the exception doesn't live on)
    """
    import datetime
    today = today or today_iso()
    bg = gate_settings(root)
    maxr, senior = int(bg["max_waiver_renewals"]), bg["renewal_roles_after_limit"]
    soon = (datetime.date.fromisoformat(today) + datetime.timedelta(days=int(bg["waiver_due_soon_days"]))).isoformat()
    qs = load_sme(root)["questions"]
    adrs = {it["id"]: it for it in load_json(mem(root, "decisions", "index.json"), default={"items": []})["items"]}
    ctx_tables = {}
    for c in list_contexts(root):
        m = load_model(root, c)
        if m.get("accepted_version"):
            ctx_tables[c] = context_legacy_tables(root, m, load_mapping(root, c))
    waivers, followups = [], []
    for q in qs:
        if q["status"] == "waived":
            qt = set(q.get("tables") or [])
            ctxs = sorted(c for c, t in ctx_tables.items() if not qt or (qt & t))
            rb = q.get("review_by")
            revs = q.get("reviews") or []
            past = [r for r in revs[maxr:] if review_role(r) not in senior]
            waivers.append({"id": q["id"], "question": q["question"], "adr": q.get("adr"), "review_by": rb,
                            "overdue": bool(rb) and rb < today, "missing_review_date": not rb,
                            "due_soon": bool(rb) and today <= rb <= soon,
                            "renewals": len(revs), "max_renewals": maxr, "at_limit": len(revs) >= maxr,
                            "renewed_past_limit_without_senior": [r.get("by") for r in past],
                            "first_review_by": first_review_date(q),
                            "contexts": ctxs, "waived_by": q.get("answered_by")})
        sw = q.get("superseded_waiver")
        if q["status"] == "answered" and sw and adrs.get(sw.get("adr"), {}).get("status") not in ("superseded", "rejected"):
            followups.append({"id": q["id"], "adr": sw.get("adr"), "answer": q.get("answer"), "answered_by": q.get("answered_by")})
    return waivers, followups
