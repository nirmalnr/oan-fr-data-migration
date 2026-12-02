# Reference

How the migration behaves, in detail. The [README](../README.md) says what it
does in short; the runbooks ([VM with Docker](runbooks/vm-docker.md),
[Kubernetes Job](runbooks/kubernetes-job.md)) say how to run it.

- [Master Data decides what is migrated](#master-data-decides-what-is-migrated)
- [Farmer IDs](#farmer-ids)
- [Changes in farmer profile after the migration](#changes-in-farmer-profile-after-the-migration)
- [Stopping, resuming and fixing](#stopping-resuming-and-fixing)
- [Record history](#record-history)
- [Health report](#health-report)
- [Reports](#reports)
- [What it creates](#what-it-creates)
- [How it works](#how-it-works)
- [Two ways to load](#two-ways-to-load)
- [Options](#options)

## Master Data decides what is migrated

Code lists and locations belong to the Master Data Service. The registry
validates coded values against it and builds location hierarchies from it. So
before a run writes anything, it loads every code list and every location from
the Master Data Service, through the registry's own client
(`openg2p_registry_core.helpers.master_data`). Then:

- **Coded values.** A value is migrated only if Master Data has it in that
  column's code list. Which code list a column uses comes from the registry's
  own form metadata (`g2p_register_sections`). A value Master Data doesn't have
  is left empty, and reported as `dropped: not in Master Data (<LIST>)`. A list
  column, such as income sources, keeps the values Master Data has and drops
  the rest.
- **Locations.** A location is migrated only if its P-code is in Master Data,
  and its hierarchy is built from Master Data. If the kebele isn't there, the
  record is placed at its woreda, then zone, then region. A land's kebele that
  Master Data doesn't have is left empty.
- **Verify** checks every coded value and every location in the registry
  against Master Data again.

A record migrated while a value was missing keeps that field empty. A rerun
skips households that are already there, so if Master Data gains the value
later, the field isn't filled in.

The settings are the ones the chart's Jobs use:

| Setting | Value |
|---|---|
| `MDS_API_URL` | The Master Data Service, e.g. `http://commons-services-master-data-api` |
| `MDS_TOKEN_URL` | The Keycloak token endpoint |
| `MDS_CLIENT_ID` / `MDS_CLIENT_SECRET` | The registry's confidential client |

Without `MDS_API_URL`, a run refuses to start. The exception is `--pack-only`,
which checks against the country pack instead, for local tests only.
`dev/fake-mds.sh` starts a local stand-in that serves the pack, and it can
leave values out to show what happens to them:

```sh
dev/fake-mds.sh CROP_TEFF,ET04041110        # Master Data without teff and one kebele
./run.sh migrate
```

## Farmer IDs

A farmer who has a Farmer ID in farmer profile (`FR-` and 10 digits) keeps it in
Gen2. Gen2 gives a number to every other farmer after the load, from the pool of
its ID generator: a table of numbers made in advance at random, each `AVAILABLE`
or `TAKEN` (`id_pool_farmer`, in the ID generator's own database). A number made
at random can be a farmer profile one, so every farmer profile number is marked
`TAKEN` there before farmers are loaded. Gen2 then never gives it to someone else.

The migration reaches that database through a setting of its own, `IDGEN_DSN`.
The ID generator has no call to mark a number as taken, so the migration writes
the table directly.

**Any shape.** A Farmer ID is carried over as farmer profile has it, whatever its
shape (8 digits, `fr-`, no `FR-`), because it can be on cards and in other systems.
Only spaces around it are left out. `--check-ids` and the health report count the
ones that aren't `FR-` and 10 digits, without holding the load back: Crop and
Livestock, and other systems that check the shape, may not accept them. A number
can't clash with one Gen2 makes unless it has 10 digits, so those are the ones
reserved, however they are written (`fr-0123456789`, `0123456789`).

**Which numbers.** Every person's: a person's `unique_id` is their number, and
farmer profile shows it as the Farmer ID only for a person marked as a farmer. A
person who isn't a farmer, or is archived, has a number too, and it is reserved
as well.

**The steps**, for the full load and for every later run. The runbooks ([VM](runbooks/vm-docker.md#c-the-load),
[Kubernetes](runbooks/kubernetes-job.md#c-the-load)) have them in their place
among the others:

| Step | Command | What it does |
|---|---|---|
| 1. Check | `migrate.py --check-ids` | Run it yourself: the load doesn't. Read only. Lists, in `farmer-ids.csv`, the Farmer IDs that aren't `FR-` and the person's `unique_id`, that another person in farmer profile has too, or that another farmer has in Gen2. Exit code 3 if there are any: resolve them in farmer profile first. It also lists, with `holds_back_the_load` = `no`, the ones that aren't `FR-` and 10 digits: they are carried over as they are |
| 2. Pause | (in Gen2) | Stop the scheduled job `functional_id_allocation_beat_producer`, and wait until `g2p_functional_id_generation_queue` has no row `PROCESSING`. Leave `functional_id_generation_required` on |
| 3. Reserve | `migrate.py --reserve-ids --allocation-paused` | Marks every farmer profile number `TAKEN`: added when the pool doesn't have it, changed when it is `AVAILABLE`, left when it is `TAKEN`. Never deletes. Safe to run again. `--dry-run` shows the counts and keeps nothing |
| 4. Load | `migrate.py --all` | Refuses before writing anything when a Farmer ID it would load isn't `TAKEN`, or `IDGEN_DSN` isn't set. A dry run or `--sql-out` only says so |
| 5. Queue | (end of the load) | Farmers without a Farmer ID are queued for one, as before. The queueing refuses when a record that has its number is also waiting in the queue: the allocation worker would write over it |
| 6. Check, resume | `verify.py`, `health.py` | The health report's IDs area has four checks on this. Then start the scheduled job again |

`--no-id-reservation` loads without step 4's check: for local tests only, where
there is no ID generator. Gen2 could then give a loaded Farmer ID to someone else.

The migration assumes Gen2 had no farmers of its own when the first load started,
and that the ID generator was set to 10 digits from the start (the deployment sees
to both). A farmer in Gen2 that the migration didn't load is flagged in the health
report, not handled.

## Changes in farmer profile after the migration

If farmer profile is still used after the migration, **run the same command,
`migrate.py --all`, again** (for the Job: delete it and apply it again), with
Gen2's number allocation paused and the new Farmer IDs reserved first, and
`history.py apply` after: the runbooks' part E ([VM](runbooks/vm-docker.md#e-later-runs),
[Kubernetes](runbooks/kubernetes-job.md#e-later-runs)) has the steps. It
compares every household with what was migrated, and brings what changed. For
600,000 farmers that is estimated at about 15 minutes, scaled from a laptop test
(20,000 farmers compared in 29 seconds with 4 workers); expect more against
production over the network:

| In farmer profile since | In the registry |
|---|---|
| a new farmer or household | added |
| a value changed (name, phone type, land size, ...) | **written over** with farmer profile's |
| a new phone, land, crop or member | added to the household |
| a member left, moved or became head | memberships rebuilt: the old ones INACTIVE, the new ones added |
| archived or deleted, a phone disabled, a land or crop removed | **set INACTIVE**, never deleted |
| archived, then restored | active again |
| approved (a draft or rejected farmer) | active, with the time and user of the approval |
| rejected or set back to draft | **set INACTIVE**, with the reason |

> **Farmer profile wins, unless the registry has edited the household.** A
> household that staff have changed in the registry since it was migrated is not
> touched, whatever changed in farmer profile: it is a **conflict**. The run lists
> it (sheet Conflicts) and ends with exit code 3. A person decides, for each
> household, which side to keep.

**Settling conflicts.** Both commands take one or more household keys (column
Household of the sheet Conflicts), separated by spaces. Neither runs over the
other households.

| Command | The registry | Later |
|---|---|---|
| `migrate.py --resolve household-12 solo-40` | **Kept as it is.** Nothing in it changes. Farmer profile's change is recorded as seen; records farmer profile no longer has stay active (`KEPT`) | The household stays edited: if farmer profile changes it again, it is a conflict again |
| `migrate.py --overwrite household-12 solo-40` | **Farmer profile's version is written over the registry's edits**, as for any update: values written over, records added, records farmer profile no longer has set inactive. Each value the registry had is kept in `migration.change` as `OVERWRITTEN`, with the value before | Edits made before the overwrite no longer count: farmer profile's next changes are brought. A new edit in the registry makes it a conflict again |

To make the change in the registry by hand, do it there, then `--resolve` the
household. Locally: `./run.sh resolve <household> ...` and `./run.sh overwrite
<household> ...`. Both take the run lock, like a migration, and are recorded in
`migration.run`. `--overwrite` can be tried with `--dry-run` first.

"Edited in the registry" means its history has a row for the record that the
migration did not write: the registry writes one for every approved change. A
change made in the registry's database directly, without history, is not seen.

What is kept on an update: the farmer and household numbers (`FR-`, `HH-`), when
the record was created, and what the registry's own workers fill in. Who
created it and who last approved it are farmer profile's, and brought like any
other value.

A registry migrated by a version before the record status, approval and Fayda
ID changes (issues #4, #5, #6, #7, #8 and #10) is brought up to date by the next `--all` run:
farmer profile's rows now carry who created and who approved them, so every
household shows as updated once, and households edited in the registry since as
conflicts. The
completion scores of updated farmers are queued to be computed again. Each
value written over, record added and record set inactive is in the table
`migration.change` and in the report's sheets Updated and Set inactive. Updates
write no record history themselves: run `history.py apply` after the delta, and
the changes farmer profile logged become versions (see [Record history](#record-history)).

Only an `--all` run sets records inactive: with `--ids` or `--limit`, a farmer
not asked for may simply not have been chosen. `--dry-run` shows what would
change, and keeps nothing. `--sql-out` only adds records: it refuses when
something is to be updated or set inactive.

Run `verify` and `health` after each such run. `verify` does not compare a
household the registry has edited (a warning, not a failure).

## Stopping, resuming and fixing

**The household is migrated whole or not at all:** the household, its members, and
their phones, lands and crops. A farmer in no household is one of their own.
Households that share a member go together. Batches are a matter of speed only.

**To go on after a stop, a crash or a fix, run the same command again.** What is
already in is skipped. Progress is written in the transaction that writes the
records, so the two can't disagree, whenever the run is killed.

| It ended with | What to do |
|---|---|
| Exit 0 | Everything loaded. Run `verify` |
| Exit 3: some households failed | The rest is in. Fix them in farmer profile (sheet "Failed households") and run again: only they are tried again |
| Exit 3: conflicts | The rest is in. See [Changes in farmer profile after the migration](#changes-in-farmer-profile-after-the-migration) |
| Exit 1: stopped early | Read why at the top of the summary, then run again |
| Killed | Run again |
| "another migration run is active" | Only one run works at a time. Wait for it |

What happens to each household:

| On a run, it is | Then |
|---|---|
| new, or failed before | migrated |
| already in, the same in farmer profile | skipped, without preparing it again |
| already in, **changed** in farmer profile since | **updated in the registry**, unless the registry has edited it since: then a **conflict**, not touched |
| no longer in farmer profile (archived, deleted, no longer in its household) | **set INACTIVE** at the end of an `--all` run, unless the registry has edited the household: a conflict |
| in the registry from before these tables existed | adopted, if all its records are there; reported if only some are |

Kinds of issue: `failed` (household left out), `conflict` (changed in both: not
touched), `changed` (in, but could not be compared with farmer profile), `skipped`
(a record not migrated), `dropped` (a value left out), `check` (migrated, worth a
look). Each is kept once, `OPEN` until a run finds it gone, then `RESOLVED`.

What stops a run: a database that stays away after three more tries, a table or
column that is missing, a worker process that dies twice, `--max-failures`
households failing in one run (100, in case they all have one cause), or
`SIGTERM`/Ctrl-C (it finishes its batch first). A database that is away never
marks a household as failed.

**Another source is refused.** The run remembers farmer profile's own
`database.uuid`. Another database may use the same Odoo ids for other people. If
it really is the same data, confirm with `--accept-source <uuid>`.

`database.uuid` is the ID Odoo gives a database when it is created. It is kept in
Odoo's settings table. To read it, on the farmer profile database:

```sql
SELECT value FROM ir_config_parameter WHERE key = 'database.uuid';
```

The first run saves it with every run. To see what the registry was migrated
from, on the registry database:

```sql
SELECT run_id, started_at, source_uuid FROM migration.run ORDER BY started_at;
```

A copy made with `pg_dump` and restored keeps the same `database.uuid`. One
made with Odoo's "duplicate database" gets a new one, and is refused until you
confirm it. The refusal message shows both IDs, and the `--accept-source`
command to run.

**The tables** are in the schema `migration` of the registry's database
(`deploy/migration-schema.sql`): `run`, `household_progress`, `migrated_record`,
`issue`, `change`, and `document_map` for the documents step
(`minio-to-garage/map_documents.py`). A run creates them, or brings an earlier
version's up to date, if it may; otherwise a DBA runs the file (running it
again is safe). They hold personal data: give them the access rules of the
register tables. A dry run doesn't write them.

`migrated_record` has every record that is in, with its id in farmer profile (Odoo)
and its id in the registry: farmers, households, members, phones, lands and crops,
and the household and member made for a farmer in none (`solo_household`,
`solo_member`, under the farmer's Odoo id). To find either from the other:

```sql
SELECT gen2_id FROM migration.migrated_record WHERE kind = 'farmer' AND odoo_id = 12;
SELECT kind, odoo_id FROM migration.migrated_record WHERE gen2_id = '<internal_record_id>';
```

What is open:

```sql
SELECT severity, entity, odoo_id, field, value, reason
  FROM migration.issue WHERE status = 'OPEN' ORDER BY severity;
```

`TARGET_DSN` must reach Postgres directly, not through PgBouncer in transaction
mode: the lock that allows one run at a time is a session lock.

**Not covered:** the same person as two records (twice in farmer profile, or in
the registry already through intake). The migration doesn't compare people.

## Record history

`history.py` brings farmer profile's record history into the registry, after
`migrate.py`. It reads farmer profile and its audit database (`AUDIT_DSN`, where
farmer profile's change log is), and writes only to the registry.

The two keep history differently:

| | Farmer profile (Gen1) | Farmer registry (Gen2) |
|---|---|---|
| Where | An audit database of its own: `g2p_change_log` (one row per change of one record: who, when, which request) and `g2p_change_log_line` (one row per field: old and new value) | One history table per register, e.g. `g2p_register_history_farmers` |
| One entry is | One field's change | A full copy of the record, as approved |

What it does:

| Records | In the registry's history |
|---|---|
| A farmer that was approved in farmer profile, with its household, members, phones, lands and crops | One version when the farmer was first approved (the **baseline**), then one version for each change after it that changed the record in the registry. The newest version is the record as it is now |
| A farmer that was never approved (draft, rejected) | One version: the record as migrated (**version1**). Its changes are not versions |
| Every farmer profile change and update request | Kept unchanged in the registry's database (the **archive**): `migration.gen1_change_log`, `gen1_change_log_line`, `gen1_change_request` |

How a version is made:

- **Going back from today.** The record as farmer profile has it now is the
  newest state. Going back through the change log, newest first, each change's
  old values are put back: that is the record before the change.
- **The migration's own conversion.** Each earlier state goes through the same
  transform and registry hooks as `migrate.py`. So a version holds what the
  migration would have written then, with the same codes and locations.
- **One request, one version.** Changes made in one farmer profile request
  (`http_request_id`) are one version. Without a request id (scripts, bulk
  edits), one user's changes in the same minute are one version.
- **Who and when.** `approved_by` is the farmer profile user (`res_users.login`),
  and `approved_at` is when the change was made. `change_request_source`:
  `AGENT_PORTAL` for a portal user (a service provider's agent), `PARTNER` for
  the administrator and OdooBot (scripts, imports, scheduled jobs),
  `STAFF_PORTAL` for other staff. A farmer approved before the change log starts
  gets a baseline dated when the log starts (or when the record was created, if
  later), approved by `farmer-profile-migration`.
- **What stays as it is.** Every version keeps the record's id, who created it
  and when, and the farmer number the registry gave it.
- **Where it shows.** Each version is written under the section and tab that
  show the record in the Staff Portal: the register's own section on a tab first.
  `history.py plan` lists them.

Every history row the migration writes is in `migration.history_version`, with
the farmer profile changes it comes from. The delta (`migrate.py --all`) and
the health check do not count these rows as edits made in the registry.

What each farmer profile field line became is in `gen1_change_log_line.used`:

| `used` | Meaning |
|---|---|
| `version` | It is in a version |
| `no_gen2_change` | It changes nothing the registry keeps (e.g. a value that has no registry code) |
| `no_gen2_field` | The registry has no column for it (review, sharing, Odoo's own fields) |
| `not_in_registry` | Its record was left out by the migration (e.g. a phone that is not a number) |
| `before_approval` | Made before the farmer was first approved |
| `not_approved` | The farmer was never approved |
| `not_a_change` | A read, not a change |
| `unparsed` | Its old value could not be read: the version before it keeps the newer value |
| `old_value_unknown` | A "fast" log, which does not record the old value, with no earlier change to take it from |

Photos: farmer profile logs each photo in five sizes. The largest
(`image_1920`) is kept once per distinct photo, in `migration.gen1_image`, and
the line holds its `sha256:`. The four smaller copies are not kept
(`values_kept = resized`). Photos are not versions: the registry's photo
document is moved separately.

```
python history.py plan              what there is and what would be done; writes nothing
python history.py apply             archive, update requests, then versions (safe to run again)
python history.py apply --only archive|requests|versions
python history.py apply --households household-12 solo-40
python history.py validate          the checks below; exit code 3 if one fails
python history.py evidence FR-...   one farmer's history, in the registry and in farmer profile
```

Locally: `./run.sh history plan` and so on.

**Order.** `migrate.py --all`, then `history.py plan`, `apply` and `validate`. Run
it before users edit records in the registry. A household is done whole, and
only when the registry has it as farmer profile has it now. Each run writes
`left-out.csv` with the households it left out, and why:

| Why | What to do |
|---|---|
| `gen1_changed` | Farmer profile changed it since it was migrated: run `migrate.py --all`, then `apply` again |
| `has_gen2_history` | It was edited in the registry before its history came: its history stays the registry's |
| `not_loaded (...)` | It is not in the registry (failed, conflict, removed) |
| `failed (...)` | Its history could not be built: the error says why |

After every later delta run, run `apply` again. The households that changed
get versions for their new changes, and nothing is written twice. A household
whose farmer was never approved gets a new version1 when the delta changes it.

`validate` checks:

- every record of a household that is in has at least one version;
- every version the migration wrote is in the history table, for its record;
- the newest version is the record as it is (unless the registry has a newer version of its own);
- the archive has every farmer profile change, field line and update request (counts against farmer profile);
- every field line of a household that is in says what it became (`used`).

Not brought:

- A phone, land, crop or membership deleted in farmer profile: it is not in the
  registry, and earlier versions of its farmer do not show it. Its changes stay
  in the archive.
- Changes by farmer profile users excluded from its change log
  (`users_to_exclude_ids`) were never logged. An earlier version can miss them.
- Odoo's chatter (`mail_message`) and its `request` model, as in the field map.

## Health report

`./run.sh health` says whether the migration is healthy, in numbers: after `migrate`
and `verify`. A load over every farmer (`--all`) that reaches its end also
measures it, into the Health sheet of `migration-report.xlsx`. A run over some
farmers (`--limit`, `--ids`) does not: the health is the whole migration's, and
measuring it takes as long after one household as after all. Run `health` then.

| Part | Answers |
|---|---|
| Reconciliation | Where did every Gen1 record go? Each is in one group: loaded, failed, not added, left out with a reason, out of scope, not reached, or **unexplained**. They add up to Gen1's records |
| Run health | Did the last run complete, what failed, do farmers and households have their numbers and scores? |
| Quality | Is a value lost without a reason, what was left empty, do links and heads hold, are IDs shared? |
| IDs | Has every record both IDs, did Gen1's IDs arrive? |
| Trend | The same numbers, snapshot by snapshot |

| Result | Meaning |
|---|---|
| `GREEN` | As it should be |
| `AMBER` | Needs a look, or is not finished |
| `RED` | Blocks sign-off: unexplained records, failed households, a last run that didn't complete, values that don't match Gen1, broken links, records without both IDs, Farmer IDs that changed |
| `NOT CHECKED` | Not measured yet, and never green. What `verify` finds counts until the next load, and only when it ran over every farmer |
| `INFO` | A number without a target |

It exits 0 when green or amber, 3 when red, 1 when it couldn't measure. Every sheet and
metric is explained in [reading-the-reports.md](quality-assessment/reading-the-reports.md).

**What it doesn't judge** is Gen1's own data: an age that is wrong in Gen1 and arrives
unchanged is a correct migration. Records edited in Gen2 since (the registry's history
has a row for them that the migration didn't write), and households changed in Gen1 since, are not compared.

The results are kept in the schema `migration_report` of the registry's database
(`snapshot`, `measure`; `deploy/migration-report-schema.sql`), e.g. for dashboards.
They and `health-report.xlsx` hold counts only: no names, numbers, IDs or error
messages. `migration-report.xlsx` still holds personal data.

## Reports

The files themselves are listed under [What it creates](#what-it-creates).

### The field report

The script itself works out every number in `summary.txt` and in the workbook from the two
databases. A dry run reports the same, counted from the rows it would have
written.

The workbook starts with what happened: Summary, Failed households, Changed in
Gen1, Issues and Runs. The last sheets are the mapping, which is the same in every
run but for the counts. They say what the migration covers, not how a run went.
The Summary lists only its exceptions: fields that hold data and don't reach Gen2.

- **Mapping - Gen1 fields** lists every field of the farmer profile models
  read. The list is read from Odoo's own field table, so it shows what the
  database has, not what the code expects. For each field it gives its status
  and Gen2 column, and how many of the migrated records hold a value.

  | Status | Meaning |
  |---|---|
  | Migrated | The value is carried to a Gen2 column |
  | Recomputed in Gen2 | Gen2 computes the value again from migrated data |
  | Not migrated yet | Gen2 has a column for it, but this migration doesn't write it yet |
  | No Gen2 column | Gen2 has nowhere to put it, so it can't be added |
  | Not carried: Odoo workflow | Review, change-request, consent or data-sharing state of the old system |
  | Odoo technical | Odoo's own bookkeeping |
  | Not reviewed | A field the field map doesn't know yet. It should be 0: when a new field appears, add it to the map |

- **Mapping - Gen2 columns** lists every column of the registers in scope, where its
  value comes from, and how many migrated records hold a value.

  | Status | Meaning |
  |---|---|
  | Filled from farmer profile | Taken from a farmer profile field |
  | Derived during migration | Computed by the migration, e.g. Ethiopian-calendar dates, land totals, locations |
  | Set by the registry | Filled by the registry's insert hooks, e.g. `record_name`, `search_text` |
  | Generated after the load | Generated by the registry's workers after the load (below) |
  | Not migrated yet | The column exists, but this migration doesn't write it yet |
  | Not in farmer profile | Farmer profile has no data for it, so it stays empty |

The statuses come from `farmer_profile/fieldmap.py`, which states what happens
to each field. `farmer_profile/transform.py` does the work, so keep the two in
step. `tests/test_fieldmap.py` checks that every Gen2 column the map names
exists.

### Generated after the load

When a record is approved, the registry queues work for its workers. At the
end of a run (not a dry run, and not one that stopped early), the migration
queues the same work for every migrated record that doesn't have it yet:

- **Functional ids, Farmer and Household:** a row in
  `g2p_functional_id_generation_queue` and a `TEMP-` placeholder id, exactly
  as the registry's approval does. The ID worker then allocates the real id.
  A farmer that already has a farmer profile `farmer_id` keeps it. The queueing
  refuses when such a farmer also has a request waiting: the ID worker would
  write over the number (see [Farmer IDs](#farmer-ids)).
- **Completion scores, Farmer:** one `g2p_completion_score_computation_queue`
  row per section, about 35 rows per farmer. Use `--no-completion-scores` to
  leave them out.

Record history (`g2p_register_history_*`) is written after the load by
`history.py`: see [Record history](#record-history).

## What it creates

**A folder per run,** in `out/` locally (`/out` in the image). It's named
`<UTC time>-migrate` or `<UTC time>-verify`, and nothing is overwritten, so
the folders are the record of every run. `out/` is not committed.

| File | Run | Contents |
|---|---|---|
| `summary.txt` | both | The summary printed at the end of the run. For a migration: records read, added and already there; farmer profile fields per status, and how many hold data; registry columns per status, and how many are filled; what was queued after the load; the data that didn't reach the registry; the issues by kind. For a verification: the verdict and every check that didn't pass. |
| `migrate.log` / `verify.log` | both | The full log, also printed: settings (passwords masked), every batch with its counts and time, errors with their traceback, and the summary |
| `summary.json` | both | The same counts, for scripts |
| `migration-report.xlsx` | migrate | Sheets: Health, Summary, Failed households, Conflicts, Updated, Set inactive, Not compared, Issues summary, Issues, Runs, Batches, and the mapping (see [Reports](#reports)) |
| `issues.csv` | migrate | Every issue, of every run so far: a household that failed or is a conflict, a value left out, a record not migrated, or something worth a look. A dry run lists its own only |
| `migration.sql` | migrate with `sql` / `--sql-out` | The load as one SQL transaction, to review and run with psql (`./run.sh apply` locally) |
| `health-report.xlsx` | health | The health metrics: Overview, Reconciliation, Run health, Quality, IDs, the splits, Trend. Counts only |
| `verify-report.xlsx` | verify | Sheets: Summary with the verdict, Checks, Columns (values compared per column), Differences |
| `differences.csv` | verify | Every value that differs |

**In the registry database,** written by `migrate` or `apply`, never by a dry
run, `sql` or `verify`:

- **The records:** households, farmers, household members, phone numbers,
  lands and crops in their `g2p_register_*` tables. Its id comes from its Odoo
  record, and `migration.migrated_record` lists it: that table, not
  `created_by`, is what says a record is the migration's. `created_by` is
  farmer profile's user who created the record, and `last_approved_by` /
  `last_approved_at` the user and time of the farmer's last approval there
  (`farmer-profile-migration` when farmer profile has no user, or the farmer
  was never approved).
- **Progress and issues:** the tables of the `migration` schema. See [Stopping, resuming
  and fixing](#stopping-resuming-and-fixing).
- **Queued work for the registry's workers:** rows in
  `g2p_functional_id_generation_queue` (farmer and household ids) and
  `g2p_completion_score_computation_queue` (farmer completion scores).

Farmer profile is only ever read.

**Locally, in Docker,** set up by `./run.sh setup`:

| What | Name | For |
|---|---|---|
| Container | `fr-migration-target` | The local registry database (Postgres, port 55440). `./run.sh reset` empties it. |
| Container | `fr-migration-mds` | The local Master Data stand-in |
| Network | `fr-migration` | Joins them. The `fp-db` farmer profile container is attached to it. |
| Volume | `fr-migration-pydeps` | `openpyxl` and `pytest`, installed once |

To remove all of it:

```sh
docker rm -f fr-migration-target fr-migration-mds
docker network disconnect fr-migration fp-db
docker network rm fr-migration
docker volume rm fr-migration-pydeps
```

## How it works

1. **Select.** `source.py` picks the farmers in scope: `res_partner` rows that
   are registrants, are not groups, and are active. They are ordered by
   household. `units()` groups them into whole households, which are never split
   between batches. Archived partners are not migrated.
2. **Read.** For each batch, it reads those farmers with every member of
   their households, their ids, income sources, phone numbers, lands, crops
   and enumerators.
3. **Transform.** `transform.py` turns the rows into register rows:
   - **Codes.** Odoo values go through the registry's code lists from the
     country pack (`openg2p-data`, at the commit the registry's db-seed pins:
     `OPENG2P_DATA_REF` in the Dockerfile).
   - **Locations.** Old location codes become P-codes through the pack's
     `id_map.csv`, after restoring the leading zeros Odoo dropped. A location
     that doesn't map falls back to the next level up, and this is reported.
   - **Issues.** A value that can't be carried over is left empty and recorded
     as an issue. Nothing is guessed.
4. **Finish the rows.** `load.prepare` makes each row the registry's own
   model object and runs the registry's insert hooks on it, in memory:
   `search_text`, `record_name`, and the extension's readable names. These
   are the hooks the registry runs when it saves a record, and they only read
   the record, so no database is needed. This is the slow part, so batches are
   prepared in parallel worker processes (`--workers`).
5. **Load with SQL.** One writer loads the batches in order. Each batch is
   `COPY`'d into a temporary table, then inserted with
   `INSERT … SELECT … ON CONFLICT (internal_record_id) DO NOTHING`, in one
   transaction per batch. This is how the SQL speed and the Python checks go
   together: everything is decided in Python, and only the finished rows go to
   SQL. With `--sql-out`, the same statements go to a file instead (below).
   - **Same result as the registry:** loaded rows match rows saved through the
     registry's models value for value. This was checked on all 4,966 rows of
     the local data, computed columns included.
   - **Record ids** are uuid5 of the Odoo record (`farmer-profile/<kind>/<odoo id>`).
     A record that is already there is left alone.
   - **Progress and issues** are written in the same transaction (`tracking.py`).
   - **A value the registry refuses** rolls the batch back. It is split in half
     until the household at fault is alone: the rest loads, and that one is
     recorded as failed.
6. **Finalize.** `finalize.py` queues the functional ids and completion
   scores described above.
7. **Report.** `inventory.py` counts the values on both sides, and `report.py`
   writes the workbook.

### Decisions in the transform

These are reported per record, so each can be revisited:

- **Crops and lands.** A crop is linked to a farmer in farmer profile but to a
  land in Gen2. It goes on the farmer's first land, and this is reported as a
  "check" issue. A crop of a farmer with no land is not migrated: it is
  reported as "skipped".
- **Households.** A farmer in no household gets a household of their own, as
  its head.
- **Household head.** The head is taken from the `Head` membership. If there
  isn't exactly one, it is the member marked household head, else the first
  member.
- **Local names.** Gen2 keeps one set of local names. The Amharic names are
  kept, or else the names in the farmer's own language (`*_other`).
- **Record status.** Every Odoo state is migrated, kept in `legacy_state`.
  Gen2 has no draft or rejected status, so only an approved farmer (or one
  approved with a change asked for since, `update_requested`) is `ACTIVE`. A
  draft, rejected or disabled farmer is `INACTIVE`, with the reason in
  `record_status_reason`: the rejection or disabling reason, or "Not approved
  in farmer profile (draft)". A farmer's phones, lands and crops follow the
  farmer. A household is `ACTIVE` when one of its farmers is, and its members
  take the household's status, so an active household keeps its head.
- **Approval.** `last_approved_at` and `last_approved_by` are the latest
  change of the farmer's `state` to Approved in Odoo's tracking
  (`mail_tracking_value`, matched on the label in every language). The
  farmer's household, members, phones, lands and crops take the farmer's (a
  household its head's). A farmer never approved takes its last change, and
  `farmer-profile-migration`.
- **Foundational id.** It is the UID (FIN), else the FAN, without spaces (farmer
  profile writes a FIN as `0000 0000 0000`). Gen2 takes 12 or 16 digits only:
  a value that is not is left out and reported, and the FAN is used when the
  UID is not valid. `national_id_masked` is twelve `*` and its last four
  digits.
- **Crop disease.** The registry's `INFESTATION_AGENT` list is coarser than
  farmer profile's diseases. A disease without an agent of its own becomes
  `AGENT_OTHER`, and its name is reported.

### Not migrated yet

These have Gen2 registers or columns:

- Livestock
- Farm inputs
- Membership details (cooperatives, clusters)
- Documents, the farmer's photo, and land certificates (files)

They show as "Not migrated yet" in the report, with how many records hold
data.

## Two ways to load

- **Direct (default):** each batch is loaded into the registry as soon as it's
  ready.
- **A SQL file to review first:** `migrate.py --all --sql-out` writes
  `migration.sql` in the run folder and only reads the registry. Python does
  everything as in a direct run: transform, Master Data check, hooks, and the
  report with every issue. Then:

  1. **Review it.** The header says what it is. Each table's finished rows are
     `COPY` data into a temporary table. The changes come at the end, readable:
     one `INSERT … ON CONFLICT DO NOTHING` per table, then the functional-id
     and completion-score queueing.
  2. **Run it** in one transaction. If any statement fails, nothing is kept:
     ```sh
     psql -v ON_ERROR_STOP=1 -f migration.sql "<registry database>"
     ```
     psql prints the rows each table got. It refuses to run a second time, beside
     another migration run, or on a registry that has been migrated into since the
     file was written. Unlike a direct run, one value the registry refuses rolls back
     the whole file.
  3. **Run `verify.py`**, as after a direct run.

  The file is a snapshot. Generate it close to when you run it, because
  records changed in farmer profile or Master Data afterwards aren't in it.
  Locally it's about 4.5 KB per farmer.


## Options

Of `migrate.py`:

| Option | Effect |
|---|---|
| `--batch-size N` | Farmers per transaction, in whole households. The default is 500. |
| `--workers N` | Processes preparing batches in parallel. The default is up to 4. |
| `--sql-out` | Writes `migration.sql` instead of loading. See "Two ways to load". |
| `--max-failures N` | Stops when N households failed in this run. The default is 100. |
| `--stop-on-error` | Stops after the first household that fails. By default it is recorded and the run goes on. |
| `--accept-source UUID` | Goes on although the registry was migrated from another farmer profile database |
| `--status` | Shows how far the migration is and what is open |
| `--no-finalize` | Doesn't queue the functional ids and scores |
| `--finalize-only` | Only queues them |
| `--ids ...` | Migrates only these Odoo partner ids |
| `--check-ids` | Lists the Farmer IDs that wouldn't arrive as they should. Read only. Not part of the load: run it before |
| `--reserve-ids` | Marks every farmer profile number `TAKEN` in Gen2's ID generator. Needs `--allocation-paused` |
| `--no-id-reservation` | Loads without checking that the Farmer IDs are reserved. Local tests only |
