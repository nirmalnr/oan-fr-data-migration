# Farmer Profile to Farmer Registry Migration

Moves the farmer profile registry (Gen1: Odoo, `g2p_ati`) into the Farmer
Registry (Gen2: OpenG2P Registry 1.2, `farmer-registry`): farmers, households
and their members, phone numbers, lands and crops, and their record history.

It reads farmer profile's database read-only and writes the registry's tables
directly, through the registry's own models, so every record is what the
registry itself would have saved. It does not go through the intake forms,
which need two approvals per record.

> **Safety model:** the source connection is read-only, target writes are
> transactional and can be run again safely, dry runs are rolled back, and an
> independent verification compares migrated records with the source.

**To run it on staging or production, follow a runbook:**

- [On a VM, with Docker](docs/runbooks/vm-docker.md): `docker run` from a VM
  that reaches every database.
- [As a Kubernetes Job](docs/runbooks/kubernetes-job.md): in the registry's own
  cluster.

## What it does

| | |
|---|---|
| **Households, whole** | A household is migrated with all its members, phones, lands and crops, or not at all. A farmer in no household gets one of their own |
| **Only what Master Data has** | Codes and locations are checked against the registry's Master Data Service. A value it doesn't have is left empty and reported, never guessed |
| **Farmer IDs kept** | A farmer keeps their Gen1 Farmer ID. Every Gen1 number is reserved in Gen2's ID generator first, so Gen2 never gives it to someone else. Farmers without one get a number from Gen2 after the load |
| **Resumable** | Run the same command again after a stop, a crash or a fix: what is in is skipped. A household that fails is recorded, and the rest goes on |
| **Later changes** | While Gen1 is still used, the same command brings its changes: new records added, changed values written over, removed records set inactive. A household also edited in Gen2 is a conflict, left for a person to decide |
| **Record history** | Gen1's change log becomes versions in the registry's history, and is archived unchanged beside it |
| **Checked** | A verification compares every value with Gen1 and Master Data. A health report accounts for every Gen1 record and flags what blocks sign-off |
| **Reported** | Every run writes a folder: its log, a summary and an Excel report with every issue |

Each is explained in detail in [docs/reference.md](docs/reference.md).

## The programs

They run in the migration's image, which is built on the registry's own
staff-api image (see [Dockerfile](Dockerfile)): the migration writes through
that image's models, at the version the registry runs.

| Program | What it does | Writes to Gen2 |
|---|---|---|
| `preflight.py` | Checks that every database and Master Data can be reached, from where it runs | No |
| `migrate.py --check-ids` | Lists Gen1 Farmer IDs that would hold back the load (`farmer-ids.csv`) | No |
| `migrate.py --reserve-ids` | Marks every Gen1 farmer number `TAKEN` in Gen2's ID generator | The ID generator only |
| `migrate.py` | The migration: reads, transforms, checks, loads in batches, queues what the registry generates afterwards, reports. `--dry-run` keeps nothing | Yes |
| `verify.py` | Compares the registry with Gen1 and Master Data. Exit code 1 if a check fails | No |
| `health.py` | Measures the whole migration: green, amber or red. Writes `health-report.xlsx` | Its own results |
| `history.py` | Brings Gen1's record history: `plan`, `apply`, `validate` | Yes |

The order, for the first load:

1. `preflight.py`
2. `migrate.py --limit 100 --dry-run`
3. `migrate.py --check-ids`
4. Pause Gen2's number allocation (on the registry)
5. `migrate.py --reserve-ids --allocation-paused`
6. `migrate.py --all`
7. `verify.py`, `health.py`
8. `history.py plan`, `apply`, `validate`
9. Start Gen2's number allocation again, then `health.py`

The runbooks have each step with its commands, what to check before going on,
and what to do when it fails.

## Settings

`.env.example` lists them all.

| Setting | What | Used by |
|---|---|---|
| `SOURCE_DSN` | Farmer profile's Odoo database, libpq form (`host=... dbname=... user=... password=...`). A read-only user | Everything |
| `AUDIT_DSN` | Farmer profile's audit database (its change log), libpq form, read-only | `history.py` |
| `TARGET_DSN` | The registry's database, SQLAlchemy form (`postgresql+psycopg2://user:password@host:5432/db`). Postgres directly, not PgBouncer | Everything |
| `IDGEN_DSN` | Gen2's ID generator database, libpq form. Its user needs `SELECT`, `INSERT`, `UPDATE` on `id_pool_farmer` | `--check-ids`, `--reserve-ids`, a load |
| `MDS_API_URL`, `MDS_TOKEN_URL`, `MDS_CLIENT_ID`, `MDS_CLIENT_SECRET` | The Master Data Service the registry uses, signed in as the registry's client | `migrate.py`, `verify.py` |
| `/out` (`REPORT_DIR`) | Where the run folders go | Everything |

## Run it locally

```sh
./run.sh setup        # once: starts the local Master Data and an empty registry database
./run.sh preflight    # can every database and Master Data be reached?
./run.sh dry-run      # migrate everything, then roll back: nothing is kept
./run.sh migrate      # migrate everything for real
./run.sh verify       # check the result
./run.sh health       # health-report.xlsx
./run.sh help         # every command: sql, apply, fresh, status, summary, report, reset, test, history, ...
```

- **Picking farmers:** `./run.sh dry-run --limit 10` or `./run.sh migrate --ids 12 40`.
  Options of `migrate.py`, such as `--workers 2`, pass straight through.
- **Settings:** `run.sh` reads `.env`. Without `SOURCE_DSN` and `TARGET_DSN` it
  uses the local containers; without `MDS_API_URL`, the local Master Data
  stand-in that `setup` starts.
- **Farmer IDs:** there is no ID generator locally, so a load that would bring a
  Farmer ID needs `--no-id-reservation`. Dry runs only warn.
- **History:** `./run.sh history plan` (and `apply`, `validate`) needs `AUDIT_DSN`.

You need:

- **The registry.** `REGISTRY_IMAGE`, a registry staff-api image with the Farmer
  extension, or `REGISTRY_REPO`, a checkout of `farmer-registry` (default
  `~/farmer-registry-develop`). `run.sh` mounts this code into the registry's
  image, so no image is built locally.
- **Farmer profile.** A copy in the `fp-db` container; `SOURCE_DB` picks the
  database (default `odk_a`).
- **The country pack.** `~/openg2p-data`, at `OPENG2P_DATA_REF` (see the
  Dockerfile).

What `setup` creates in Docker, and how to remove it:
[reference, What it creates](docs/reference.md#what-it-creates).

## Files

```
preflight.py, migrate.py, verify.py, health.py, history.py   the programs
run.sh                    the local commands
farmer_profile/           the migration's code
  source.py                 reads farmer profile (Odoo) read-only
  transform.py              Odoo rows -> registry rows; every value it can't carry over becomes an issue
  codes.py, geo.py          Odoo values -> registry codes; old location codes -> P-codes
  masterdata.py             Master Data's code lists and locations
  load.py                   runs the registry's hooks in memory, then COPY + INSERT, or writes migration.sql
  finalize.py               queues the functional ids and completion scores the registry generates
  farmer_ids.py             Gen1's Farmer IDs: checks them, reserves their numbers in Gen2's ID generator
  fieldmap.py               what happens to every farmer profile field, where every registry column comes from
  tracking.py               the progress and audit tables: what a rerun resumes from
  history.py, gen1_log.py   the record history
  verification.py           the checks verify.py runs
  health.py, health_report.py  the health metrics, and their workbook
  report.py, summary.py, runlog.py, inventory.py  the reports, the run folder and the log
tests/                    tests (./run.sh test)
Dockerfile                the job image, built on the registry's own staff-api image
deploy/job.yaml           the Kubernetes Job
deploy/*.sql              the migration's own tables in the registry's database
dev/                      local helpers, used by run.sh
docs/
  runbooks/                 how to run it: on a VM with Docker, as a Kubernetes Job
  reference.md              how it behaves, in detail
  migration-approach.md     the approach
  quality-assessment/       how the result is assessed and signed off; what every report says
.env.example              every setting
```
