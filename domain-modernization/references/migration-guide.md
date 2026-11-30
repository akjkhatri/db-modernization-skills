# Flyway and data-migration guide

## Schema migrations (Flyway)
- Only `accept_model.py` writes versioned files, into `<repo>/<standards.flyway.location>` (default `db/migration`). The name is `V<UTC timestamp>__<context>_<description>.sql`. The timestamp is forced above the latest existing version, so versions stay unique and increasing even when several contexts are accepted on the same day.
- Each file covers one context (`one_context_per_migration`). Never edit an applied file; bump the model and generate a new one.
- `pending/preview.sql` is a scratch preview for review. It is never applied.
- Flyway config notes for the team:
  - `flyway.locations=filesystem:db/migration`
  - `flyway.schemas` should list every context schema, or leave it unset and let migrations create their own schemas.
  - With feature branches merging out of order, enable `outOfOrder=true` in dev, or rebase so the newer timestamp lands last.
- PostgreSQL can't run `ALTER TYPE … ADD VALUE` in the same transaction that then uses the new value. If a migration both adds and uses an enum value, split it into two migrations (accept twice).

### Changes that need care
| Change | Generated as | Watch out |
|---|---|---|
| Add NOT NULL column without default | ADD COLUMN … NOT NULL | Fails on populated tables. Add a default or do it in two steps. |
| Type change | ALTER COLUMN TYPE … USING col::type | Rewrites the table and locks it. Check the cast. |
| SET NOT NULL | ALTER COLUMN … SET NOT NULL | Fails if NULLs exist; scans the table |
| Rename (`renamed_from`) | RENAME | The app must deploy in step (expand/contract preferred) |
| Drop column/table | only with `--allow-destructive` | Needs an ADR and a backup; do it after the app stops using it |

## Data migration (one-off legacy → new)
The new application is a different system, so there is no long-running sync. Instead, each context gets re-runnable ETL scripts generated from its lineage: `<repo>/db/data-migration/<ctx>/v<NNN>/`.

**Run order per environment**
1. Apply all Flyway migrations, so the new schemas exist.
2. For each context, in dependency order (`check_conflicts.py` prints it, e.g. customer before billing):
   1. `00_prerequisites.sql`: once per database. Set up `postgres_fdw` server and user mapping, with credentials from a vault and never committed. It imports only the legacy tables this context needs, into `legacy_src`.
   2. `01_id_maps.sql`: pre-allocates new ids for every legacy key, in `migration_map.<schema>__<table>`. Idempotent.
   3. `02_precheck.sql`: one result row per data issue. Every check runs on the exact projection that `03_load.sql` inserts:
      - transform and cast failures (bad dates, invalid enum values)
      - NULLs into NOT NULL columns, including unresolved lookups
      - CHECK and UNIQUE violations
      - codes missing from seeded reference tables
      - duplicate legacy keys and orphans (shown with the legacy value)

      Each check runs on its own. A check that depends on a context not loaded yet shows as `NOT RUN` instead of failing the whole file. **An empty result means the load can run.** Every row is a decision: fix at source, add a `filter`, change a transform to default, or relax the model. Record the decision in an ADR, update the mapping, and regenerate with `generate_data_migration.py`.
   4. `03_load.sql`: a single transaction with INSERT … SELECT in FK order, `OVERRIDING SYSTEM VALUE` with the pre-allocated ids.
      `03b_corrections.sql`: correcting lines that finance asked for in a ruling (see Finance rulings below). Empty unless a ruling uses `--correct-with-line`. Safe to re-run.
   5. `04_reconcile.sql`: the reconcile report. One row per check, each with a status (`OK`, `MISMATCH`, `REVIEW`, `EXPLAINED`, `NOT RUN`, `FAILS`). Money is compared at `data_migration.reconcile.money_scale` decimal places (default 2, to the penny), or at each currency's own decimal places (`currency_scales`: JPY 0, KWD 3 …) where the table has a currency column. Rounding follows `rounding` (`half-up` = PostgreSQL `round`, `half-even` = banker's, `truncate`), as agreed with finance; `00_prerequisites.sql` creates `migration_map.round_money(x, 2)` with the same rule for use in transforms. Months are cut in `time_zone` (set this to the business's time zone, e.g. `Europe/London`):
      - **row count** per table, with any mapping filter shown in the note
      - **money total**: the raw legacy sum, the converted sum (after transforms) and the target sum, side by side. If a transform changes the total (rounding, truncation, a wrong sign), the status is `MISMATCH (conversion changes the total)`, even though converted and target agree. Derived columns (built from several legacy columns) have no raw value, so they are compared after conversion and the note says so
      - **money per row**: every legacy row is followed through its id map to its target row, and each money value is compared. The report gives the number of differing rows, the largest difference and example legacy keys. Tables with no legacy key or identity id map show `NOT RUN`
      - **money per parent**: totals per foreign-key parent resolved by lookup (e.g. invoice lines per invoice, payments per invoice)
      - **money per month**: totals per calendar month of the table's first business date column. Drift that cancels out across the whole table still shows here
      - **money per currency**: totals per currency, each rounded at its own decimal places
      - **money nulls**: legacy NULLs that became a value in the target (usually 0 via `coalesce`). That is a business decision, so the status is `REVIEW` until finance rules on it
      - **invariant**: totals that must agree inside the target, from the mapping's `reconcile_invariants`: invoice net = sum of lines, debits = credits, balance = opening + movements. If the per-row checks are OK but an invariant fails, legacy already had the inconsistency
      - **expected values for deliberate conversions**: when a transform changes units or currency on purpose (pence to pounds, FX), declare `reconcile_raw` on the column mapping so the check compares against what the value should become

      Turn checks off or change the scale in `standards.json` (`per_row`, `per_parent`, `per_month`, `per_currency`, `money_scale`, `currency_scales`, `rounding`, `time_zone`, `examples`). Projects created before v1.3 use the defaults and print a NOTE.

      **Finance rulings.** A difference is not automatically a migration bug: sometimes the legacy number was the odd one all along. Finance decides which value is correct, for a stated reporting period, with `reconcile_ruling.py`:
      ```bash
      python3 $DM/reconcile_ruling.py add --context billing --check "money per row" --target invoice_line.line_amount \
        --key "5002|1" --decision new-correct --period FY2023 --period-status closed \
        --disclosure "Disclosed in the migration report; no restatement" --adr ADR-0007 --by "Fiona Finance:data-owner" --note "why"
      ```
      - `new-correct`: legacy was wrong and the migrated value stands. Those rows count as `ruled_rows`, not differences, and totals that differ only because of them show `EXPLAINED`.
      - `legacy-correct`: the migration is wrong. The check stays `MISMATCH` (the note counts the ruled rows) until the mapping is fixed.
      - **Correcting lines** (`--correct-with-line`, v1.5.1): when finance rules that a parent is right (e.g. the invoice header, which is what the customer was billed and paid) and its lines don't add up, a ruling with `--correct-with-line` makes `03b_corrections.sql` add a child line for the difference, so the new system's invoice = sum of lines rule holds. The line is tagged with the ruling (e.g. description `Migration correction (RR-0004)`, `created_by = legacy-migration-correction`) and recorded in `migration_map.corrections`. Reconcile leaves correction rows out of the legacy-vs-target counts and totals and lists them in a `correcting lines` row. Only for `sum_of_children` invariants and **open periods**: a closed period is never corrected in place. Disclose it, and post any correction in the current period in the ledger. Required child columns with no default go in the invariant's `correction_columns`.
      - A closed period's reported figures are not restated, so accepting a difference there needs `--disclosure`. Finance may rule differently before and after the annual close, which is why every ruling carries its period.
      - Only `ruling_roles` (default `data-owner`) may rule. Regenerate the data migration after a ruling; it appears in `04_reconcile.sql` and `05_signoff.md`.
   6. `05_signoff.md`: paste the reconcile output in. Every row that is not `OK` is either fixed (mapping change, regenerate, re-run) or explained (a documented filter, or an ADR) and accepted. **The data owner signs it before go-live**, and the decision is recorded in `.dbmod/decisions/`.
3. Keep `migration_map` after go-live. It is the audit trail from legacy keys to new ids, and support teams use it.

**Re-running:** truncate the context's target tables (children first), drop or keep its id maps, then run 01–04 again and update the sign-off.

**Large tables:** for tens of millions of rows, split `03_load.sql` per table and batch by legacy key ranges. Load with indexes and FKs in place unless timings say otherwise. Run `ANALYZE` after loading.

**Performance of postgres_fdw:**
- Set `fetch_size` on the server (e.g. `OPTIONS (fetch_size '10000')`) and `use_remote_estimate 'true'` for joins.
- For very large volumes, consider staging the legacy tables with `pg_dump --data-only -t` into a local `legacy_src` schema instead of reading through the FDW.

## Cutover (v2.0)
Each data-migration folder has the kit; `CUTOVER.md` is the runbook (timeline from T-14d to T+N, go/no-go list, rollback).

| File | When | What it does |
|---|---|---|
| `03_load_batched.sql` | instead of 03, large tables | commits every `batch_size` rows (standards `data_migration.batch_size`, default 50 000); progress in `migration_map.load_progress`, so after a failure you fix the cause and run it again: finished batches are skipped. Run with psql autocommit, PostgreSQL 11+ |
| `06_delta.sql` | after the load, again in the freeze | new legacy keys get ids, new rows are inserted, rows whose values differ are updated (only rows past a watermark if the table mapping sets `"change_column"`). Rows **deleted** in legacy are reported with examples, never deleted |
| `07_timings.sql` | after each rehearsal | step timings from `migration_map.run_log` per rehearsal (`SET dbmod.rehearsal = 'R1';`), total against `cutover_window_minutes`; a failed step shows as unfinished |
| `99_rollback.sql` | before the rollback deadline | empties this context's loaded tables and maps (no CASCADE). Legacy was only read, so rolling back is: point applications back at legacy, then run this. Guarded by `SET dbmod.confirm_rollback = '<context>';` |
| `cutover_check.py --context <ctx>` | go/no-go meeting | GO / NO-GO from `.dbmod`: model accepted, SME questions and waivers, inventory decisions, signed reconcile, runbook present; lists what people must confirm |

Every SQL step logs its start and end in `migration_map.run_log`, so rehearsals are timed without anyone holding a stopwatch.

## Security (v2.0)
- **Only the columns the mapping uses cross over.** `00_prerequisites.sql` creates the legacy foreign tables column by column (standards `data_migration.foreign_columns`: `"used"`, or `"all"` for the old `IMPORT FOREIGN SCHEMA`). A column is imported when its name appears anywhere in the mapping's SQL or it is a key: over-inclusive on purpose. Card numbers, bank details and other unused personal data are listed as "not imported". Foreign column types drop precision (`numeric`, `varchar`) so a catalog older than the database cannot round values silently; the target's types still enforce precision, and precheck shows any problem.
- **The id maps hold legacy keys**, which can be personal data (a national insurance number as customer key). Generation warns when they are; `migration_map` is not readable by PUBLIC; `98_purge_id_maps.sql` drops the maps after go-live and the retention period (guarded by `SET dbmod.confirm_purge = '<context>';`). After it, per-row reconcile and delta no longer work: keep the signed `05_signoff.md`.
- **`91_grants.sql`**: an application role (read/write) and a read-only role that cannot select personal, special-category or credential columns (column-level grants), from the model's `pii` classification. Roles from standards `security`.
- **`92_mask_test_copy.sql`**: masks personal data in a test copy, keyed on the primary key so uniqueness and joins hold (names `masked-<id>`, emails `user<id>@example.invalid`, birth dates to the year); amounts stay realistic. Refuses unless `SET dbmod.environment = 'test'` (or dev/staging).

## Legacy that isn't PostgreSQL
The assessment works for any database that can export its catalog as CSV (queries for SQL Server and Oracle in legacy-assessment `references/ingestion-guide.md`), and profiling has portable SQL (`profile_data.py plan --dialect sqlserver|ansi`). The data migration scripts are PostgreSQL: they read legacy through `postgres_fdw`. For Oracle or SQL Server, copy the legacy tables into a **PostgreSQL staging database** first, unchanged (ora2pg or pgloader for Oracle; pgloader, SSIS or bcp + `COPY` for SQL Server), and point `legacy_server` at the staging copy. Keep names and types as close to the source as possible so the catalog still matches, and re-run the staging copy before each rehearsal and for the final delta. A foreign data wrapper straight to the source (oracle_fdw, tds_fdw) can replace staging, but `00_prerequisites.sql` would need that wrapper's options: native support is not built in.

## Parallel run (recommended for money)
Reconcile proves the migrated data matches legacy at the moment of migration. A parallel run proves the new application calculates the same way. Template:

| Item | What to fill in |
|---|---|
| Period | e.g. one full billing cycle or month end, chosen with the data owner |
| Scope | the calculations that move money: invoice totals, VAT, balances, interest, fees |
| Inputs | the same real transactions entered or replayed in both systems |
| Compare | totals per account (parent) and per period, at the same `money_scale` as reconcile |
| Tolerance | normally zero. Any non-zero tolerance is a data-owner decision recorded in an ADR |
| Differences | each one explained: legacy bug (ADR), new bug (fix), or accepted rule change (ADR) |
| Exit | data-owner sign-off, recorded in the `Parallel run` section of `05_signoff.md` |

## Verified behaviour
`tests/run_pg_test.sh` in the package runs the whole chain against a real PostgreSQL server:
- seeds a dirty legacy database
- applies the generated Flyway files
- migrates customer, then billing
- shows the precheck catching an orphan, which makes the load fail
- applies a mapping decision and regenerates
- reconciles with every check `OK`: counts, raw vs converted vs target totals, per row, per invoice and per month
- **drift test:** changes a transform to round line amounts to 1 dp (67.08 becomes 67.10). Converted and target totals still agree, so a converted-vs-target sum alone would pass. The reconcile report flags the total, the one row (legacy key `5002|1`) and its invoice (`5002`)
- **v2.0:** `legacy_src.pymt` has no `card_no`, `bank_acct` or `sort_cd`; with 2 rows per batch and a constraint that rejects one payment, the batched load commits invoices, lines and the first payment batch, stops, and after the fix resumes without loading anything twice (row counts and per-row money OK); after a new payment, a changed amount and a deleted refund in legacy, the delta inserts 1, updates 1 and reports refund 9004 as deleted in legacy while reconcile keeps the row-count mismatch visible; timings per rehearsal show the failed run as unfinished and the total within a 240-minute window; the read-only role cannot read `display_name` or `email_address`; masking refuses outside a test environment and then masks names and emails; a trigger on `pymt` that marks invoices paid and its function (updating `inv_hdr`) are found by the inventory SQL, block go/no-go until decided, then pass; the SQL Server profiling SQL, run on PostgreSQL, finds the same orphan; rollback and purge refuse without confirmation, then empty billing and drop its id maps
- **v1.5.1:** a refund stored as +20 with type `REF` loads as -20 and matches per row when the sign rule is declared (`reconcile_raw`); a transform that forgets the sign is flagged on refund 9004, and an undeclared sign change shows as `MISMATCH (conversion changes the total)`. Half-pence lines 12.345 and -2.345 rounded with PostgreSQL `round()` (12.35, -2.35) keep the line total and the invoice total matching, and only the per-row check flags both lines against finance's half-even rule (12.34, -2.34). Invoice 5005 (header 25.00, line 24.99, open period) gets a 0.01 correcting line from the ruling, the invariant is then plainly OK, re-running adds no second line, and a correcting line for a closed period is refused
- **v1.5:** a `legacy-correct` ruling keeps that row MISMATCH until fixed; legacy amounts in pence fail every row until `reconcile_raw` declares the conversion; legacy that disagrees with itself (invoice header 67.08, lines 67.00) passes per row but fails the invoice = sum of lines invariant, and passes once finance rules (FY2023, closed, disclosed); rulings without a disclosure or by a non-data-owner are refused; a legacy NULL credit limit that became 0 shows REVIEW until ruled; banker's rounding gives 2.345 → 2.34, 2.355 → 2.36
