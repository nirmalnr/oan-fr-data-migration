# Runbook: the migration on a VM, with Docker

Moves farmer profile (Gen1) into the Farmer Registry (Gen2). Each step runs
the migration image once with `docker run`, on a Linux VM. Gen2's Postgres is
reached through a `kubectl port-forward` tunnel when it is only in the cluster
(as on OAN staging); Gen1 and Master Data directly. Settings are in one `.env`
file, and the reports land in `./out` on the VM.

- You set the environment once (step 1). After that, every command is copied
  as it is: nothing to edit.
- The values below are **OAN staging's**, read from `oan-helm`. For
  production, change step 1 only.
- Do it all on staging first, with a recent copy of Gen1. That rehearsal tells
  you how long the window must be, whether the tunnel holds, and what to fix in
  Gen1 before production. If the tunnel keeps dropping or is too slow, use
  [the Kubernetes runbook](kubernetes-job.md) instead: same steps, no tunnel.

**Contents:** [Before you start](#before-you-start) ·
[Setup](#setup) (steps 1–6) · [The load](#the-load) (steps 7–16) ·
[Getting the reports](#getting-the-reports) · [Later runs](#later-runs) ·
[If something goes wrong](#if-something-goes-wrong) ·
[Exit codes](#exit-codes) · [Run record](#run-record)

## Before you start

| You need | From |
|---|---|
| A Linux VM: 2 CPUs and 4 GB of memory free, a few GB of disk; `docker`, `kubectl`, `aws`, `python3`, `git`, `tmux` | The infrastructure team |
| From the VM: Gen1's two databases, Master Data and Keycloak (public on staging), and the cluster's Kubernetes API | The infrastructure team |
| `kubectl` rights: `pods/portforward` on the Postgres in namespace `commons` (the tunnel); `get` on Secrets in the registry's namespace; `patch` on the scheduler's Deployment | The cluster's admins |
| Pull access to the registry's images (staging: AWS ECR, account `379220350808`, `ap-south-1`) | The cluster's admins |
| Gen1's database and its audit database (the change log): host, port, name, a **read-only** user | Gen1's admins |
| A way to back up and restore Gen2's two databases | The database admins |
| A window when nobody uses Gen2, and nobody upgrades the registry from Rancher or Jenkins | The project, the cluster's admins |
| Agreement that the registry's scheduler is stopped for the window: it pauses every scheduled job of the registry | The cluster's admins |

The tunnel opens the shared Postgres, which holds every registry's data, to
the VM: the admins may prefer to grant it only for the window. Never ask for
Postgres to be exposed publicly.

**Postgres on a host of its own** (outside Kubernetes, as OpenG2P recommends
for production) can't be port-forwarded: `kubectl port-forward` only reaches
pods. Then ask for the VM to be in Postgres's network with access to port
5432, set `PG_HOST` and `PG_PORT` in step 1 to its address, and skip the
tunnel.

## Setup

Once per environment, days before the load. Nothing here changes Gen1 or
Gen2.

Everything runs in `tmux`, so a dropped SSH connection doesn't matter:
`tmux new -s migration` to start, `tmux attach -t migration` to come back.

### 1. The environment

```sh
mkdir -p ~/farmer-migration/out && cd ~/farmer-migration
git clone <this repository> code && git -C code checkout <the commit you run>
```

Then paste this, filling in the `<...>`. Paste it again in every new tmux
window.

```sh
cd ~/farmer-migration

# OAN staging (oan-helm, environments/staging). For production, change these.
export NS=farmer                                     # the registry's namespace
export BEAT=farmer-registry-celery-beat-producer     # the registry's scheduler
export BEAT_REPLICAS=1                               # its replicas, checked in step 6
export PG_NS=commons PG_SVC=commons-postgresql       # Gen2's Postgres in the cluster, for the tunnel
export PG_HOST=localhost PG_PORT=15432               # where the VM reaches it: the tunnel
export MDS_API_URL=https://master-data.qa.oanstaging.com
export MDS_TOKEN_URL=https://keycloak.qa.oanstaging.com/realms/staff/protocol/openid-connect/token
export MDS_CLIENT_ID=commons-services-staff-portal   # the registry's own Master Data client
export ECR=379220350808.dkr.ecr.ap-south-1.amazonaws.com
export IMAGE=farmer-profile-migration:<tag>          # the image built in step 3, on the VM
```

### 2. The tunnel and the helpers

**The tunnel**, in a tmux window of its own (`Ctrl-b c`, then step 1's block).
It starts again by itself when it drops. Leave it running until the end; stop
it with `Ctrl-c` twice.

```sh
while true; do
  kubectl -n "$PG_NS" port-forward --address 127.0.0.1 "svc/$PG_SVC" "$PG_PORT:5432"
  echo "tunnel dropped at $(date -u +%H:%M:%S), restarting"; sleep 2
done
```

Both Gen2 databases are on that Postgres, so the one tunnel serves both.

**The helpers**, in the window you work in:

```sh
# Run one step, print its exit code. Its reports are in ./out.
#   run_step migrate.py --check-ids
run_step() {
  docker run --name farmer-migration --network host --env-file .env -v "$PWD/out:/out" "$IMAGE" "$@"
  echo "exit code: $?"
  docker rm farmer-migration > /dev/null
}

# One SQL statement, read-only, on a database of .env.
#   sql TARGET_DSN "SELECT count(*) FROM g2p_register_farmers"
sql() {
  docker run --rm --network host -e DSN="$(grep "^$1=" .env | cut -d= -f2- | sed 's/+psycopg2//')" \
    -e PGOPTIONS="-c default_transaction_read_only=on" postgres:15-alpine \
    sh -c 'psql "$DSN" -X -At -c "$1"' sh "$2"
}

# A value of a Secret in the registry's namespace.
secret() { kubectl -n "$NS" get secret "$1" -o jsonpath="{.data.$2}" | base64 -d; }
```

`--network host` lets the container reach the tunnel at `localhost`. The name
`farmer-migration` means one step at a time: a second refuses while one runs.

### 3. Build the image

The image must be built on **the staff-api image the registry runs now**: the
migration writes through that image's models.

```sh
REGISTRY_IMAGE=$(kubectl -n "$NS" get deploy -o jsonpath='{range .items[*]}{.spec.template.spec.containers[0].image}{"\n"}{end}' | grep /staff-api)
echo "$REGISTRY_IMAGE"

aws ecr get-login-password --region ap-south-1 | docker login --username AWS --password-stdin "$ECR"
docker pull "$REGISTRY_IMAGE"
docker build --build-arg REGISTRY_IMAGE="$REGISTRY_IMAGE" -t "$IMAGE" code
```

**Go on when** `echo` printed one image and the build succeeded. Write both
images in the run record.

**If** the registry is upgraded before the load, build again.

### 4. `.env`

Gen2's passwords come from the registry's own Secrets, without being shown.
Fill in Gen1's two lines, then paste:

```sh
REG_PW=$(secret farmer-registry farmer-registry-db-user | python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.stdin.read(), safe=""))')
IDGEN_PW=$(secret farmer-registry-idgenerator farmer-registry-idgenerator-db-user)
MDS_SECRET=$(secret commons-services-staff-portal client_secret)

(umask 077; cat > .env <<EOF
SOURCE_DSN=host=<gen1 db host> port=5432 dbname=<gen1 db> user=<read-only user> password='<...>'
AUDIT_DSN=host=<audit db host> port=5432 dbname=<audit db> user=<read-only user> password='<...>'
TARGET_DSN=postgresql+psycopg2://farmer_registry_user:$REG_PW@$PG_HOST:$PG_PORT/farmer_registry
IDGEN_DSN=host=$PG_HOST port=$PG_PORT dbname=farmer_registry_idgenerator user=farmer_registry_idgenerator_user password='$IDGEN_PW'
MDS_API_URL=$MDS_API_URL
MDS_TOKEN_URL=$MDS_TOKEN_URL
MDS_CLIENT_ID=$MDS_CLIENT_ID
MDS_CLIENT_SECRET=$MDS_SECRET
EOF
)
unset REG_PW IDGEN_PW MDS_SECRET
```

`.env` is readable by you only. It holds every password: delete it when the
migration is done.

### 5. Preflight

```sh
run_step preflight.py
```

It reads only. **Go on when** every line says `OK` and the exit code is 0.

**If** a line says `FAILED`, it says why: a host the VM can't reach, a wrong
password, a missing table. `TARGET_DSN` and `IDGEN_DSN` both failing with
`connection refused`: the tunnel isn't running.

### 6. Gen2 is ready

```sh
sql TARGET_DSN "SELECT count(*) FROM g2p_register_farmers"
sql IDGEN_DSN "SELECT length(id_value), status, count(*) FROM id_pool_farmer GROUP BY 1, 2 ORDER BY 1, 2"
kubectl -n "$NS" get deploy "$BEAT" -o jsonpath='{.spec.replicas}{"\n"}'
```

**Go on when:**
- the first prints 0: Gen2 has no farmers of its own;
- the second shows only length 10: Gen2 gives 10-digit farmer numbers, like Gen1;
- the third prints `BEAT_REPLICAS` of step 1. If not, correct step 1: step 15
  puts the scheduler back to it.

**If** the first two aren't so, stop: they are set when Gen2 is deployed, not
by the migration.

## The load

One sitting. Steps 10 to 15 are the **window**: Gen2's scheduler is stopped,
and farmers without a Farmer ID have a `TEMP-` placeholder until step 15.
Whatever happens in it, **do step 15 before you leave**. Check the tunnel's
window now and then: it says when it dropped.

### 7. Dry run

```sh
run_step migrate.py --limit 100 --dry-run
```

Nothing is kept. **Go on when** the exit code is 0 and the report holds no
surprise ([Getting the reports](#getting-the-reports)): its issues are what the
load will do to these 100 farmers, e.g. `dropped`, a value Master Data doesn't
have, left empty.

### 8. Check the Farmer IDs

```sh
run_step migrate.py --check-ids
```

**Go on when** the exit code is 0.

**If** it is 3, `farmer-ids.csv` lists the Farmer IDs that would hold back the
load (`holds_back_the_load` = `yes`): repeated, someone else's in Gen2, or not
`FR-` and the person's `unique_id`. Have them fixed in Gen1, and run step 8
again. Rows with `no` are Farmer IDs of another shape, carried over as they
are: tell Crop and Livestock about them.

### 9. Freeze and back up

- Tell users Gen2 is closed until step 16, and the admins that the registry is
  not to be upgraded. Decide whether Gen1 is frozen too: if not, what changes
  in it during the load comes with the next run.
- **Back up** the databases `farmer_registry` and `farmer_registry_idgenerator`
  (OAN's practice: `pg_dump` of each). They are the way back. Write where they
  are in the run record.

### 10. Stop Gen2's number allocation

```sh
kubectl -n "$NS" scale deploy "$BEAT" --replicas=0
sql TARGET_DSN "SELECT count(*) FROM g2p_functional_id_generation_queue WHERE id_allocation_status = 'PROCESSING'"
```

**Go on when** the count is 0. Repeat the `sql` line until it is.

### 11. Reserve Gen1's numbers

```sh
run_step migrate.py --reserve-ids --allocation-paused
```

Marks every Gen1 farmer number `TAKEN` in Gen2's ID generator, so Gen2 never
gives it to someone else. **Go on when** the exit code is 0. The log ends with
the counts: write them in the run record.

### 12. Load

```sh
run_step migrate.py --all --batch-size 500
```

| Exit code | Meaning | Then |
|---|---|---|
| 0 | Every household is in | Go on |
| 3 | The rest is in; some households failed | Go on, and fix them in Gen1 for a later run (sheet Failed households). Or fix them now and run step 12 again: only they are tried again |
| 1 | It stopped: the end of its log says why. With `server closed the connection` or `connection refused`, and the tunnel's window saying it dropped: the tunnel | Fix the cause (or wait for the tunnel), and run step 12 again: what is in is skipped |

To stop it: `Ctrl-c`, or `docker stop -t 120 farmer-migration` from another
window. It finishes its batch first (up to two minutes). Step 12 again goes on
from there.

### 13. Check the load

```sh
run_step verify.py
run_step health.py
```

**Go on when** `verify.py` exits 0, and `health.py` exits 0 (green or amber).

**If** `verify.py` exits 1, a check failed: `verify-report.xlsx`. If
`health.py` exits 3, something is red and blocks sign-off: `health-report.xlsx`,
explained in [reading-the-reports.md](../quality-assessment/reading-the-reports.md).
Decide with the project whether to go on, or go back
([If something goes wrong](#if-something-goes-wrong)).

### 14. Record history

```sh
run_step history.py plan
run_step history.py apply
run_step history.py validate
```

`plan` writes nothing; `apply` can be run again. **Go on when** `validate`
exits 0. `left-out.csv` lists the households whose history was left out, and
why.

### 15. Start Gen2's number allocation again

```sh
kubectl -n "$NS" scale deploy "$BEAT" --replicas="$BEAT_REPLICAS"
```

Gen2 now gives a number to every farmer without a Farmer ID, and computes the
completion scores. Follow it:

```sh
sql TARGET_DSN "SELECT id_allocation_status, count(*) FROM g2p_functional_id_generation_queue GROUP BY 1"
sql TARGET_DSN "SELECT compute_status, count(*) FROM g2p_completion_score_computation_queue GROUP BY 1"
```

**Go on when** neither shows `PENDING` or `PROCESSING` any more. Rows
`FAILED` are farmers or scores Gen2 couldn't finish: step 16 counts them.

### 16. Final check

```sh
run_step health.py
```

**Done when** the exit code is 0: nothing red, the numbers given out and the
scores computed. Gen2 can be opened again. Stop the tunnel, and delete `.env`
once no later run is planned.

## Getting the reports

Every step writes a folder in `~/farmer-migration/out`, `<UTC time>-<program>`,
with its log, `summary.txt` and its reports. The newest:
`ls -t out | head -1`. To copy them off the VM: `scp -r <vm>:farmer-migration/out .`

| File | Step | Holds |
|---|---|---|
| `migration-report.xlsx` | 7, 12 | Summary, failed households, conflicts, what was updated or set inactive, every issue |
| `farmer-ids.csv` | 8 | The Farmer IDs to look at |
| `verify-report.xlsx`, `differences.csv` | 13 | The checks, and every value that differs from Gen1 |
| `health-report.xlsx` | 13, 16 | Counts only: green, amber, red |
| `left-out.csv` | 14 | Households whose history was left out, and why |

The reports, CSV files and logs hold personal data (`health-report.xlsx`
excepted): keep them where that data may be kept, and delete them from the VM
when done.

## Later runs

While Gen1 is still used, the same steps bring its changes: new records added,
changed values written over, removed records set inactive. Each time:

1. Step 1 and the tunnel of step 2. If the registry was upgraded since, step 3;
   if its passwords changed, step 4.
2. Steps 5, 8, 9, 10, 11 (it reserves the numbers Gen1 gave since: without it,
   the load refuses).
3. Step 12. Exit code 3 can now also mean **conflicts**: households changed in
   Gen1 and edited in Gen2 since, left untouched (sheet Conflicts). For each,
   decide, then:
   ```sh
   run_step migrate.py --resolve household-12     # keep Gen2 as it is
   run_step migrate.py --overwrite household-12   # write Gen1 over it
   ```
4. Step 13; of step 14 only `apply` and `validate`; steps 15, 16.

## If something goes wrong

**Inside the window, do step 15 before you leave.** The load can go on later:
step 12 resumes where it stopped. Numbers reserved in step 11 stay reserved,
which is harmless.

**To go back** to Gen2 as it was: stop the step, restore both backups of step
9, then step 15. The migration has no undo of its own.

| Seen | Cause | Do |
|---|---|---|
| A step fails with `server closed the connection` or `connection refused`, and the tunnel's window says it dropped | The tunnel dropped for longer than the migration's few retries | Wait for it to be back, run the step again. If it keeps happening, use [the Kubernetes runbook](kubernetes-job.md) |
| Preflight: `FAILED` for Gen1, Master Data or Keycloak, `could not connect` | The VM can't reach it | Have the network opened |
| `The container name "/farmer-migration" is already in use` | A step runs, or one ended without being removed | `docker ps -a`: wait, or `docker rm farmer-migration` if it has ended |
| `another migration run is active` | One run at a time, from anywhere | Wait for it |
| `not reserved in Gen2's ID generator` | Step 11 was skipped | Steps 10, 11, then 12. Nothing was written |
| `--reserve-ids` refuses: rows `PROCESSING` | Allocation not stopped yet | Step 10, wait, step 11 |
| `would write over it. Remove those requests first` | A farmer with a Farmer ID also waits for a number in Gen2's queue | Remove those queue rows, then `run_step migrate.py --finalize-only` |
| `was migrated from another farmer profile database` | `SOURCE_DSN` points at another Gen1 than last time | Check it. If it is the same data, add `--accept-source <uuid>` as the message says |
| `SchemaMismatch` | The image was built on another registry version | Step 3 again |

## Exit codes

| Program | 0 | 1 | 3 |
|---|---|---|---|
| `preflight.py` | Everything reached | Something not reached | |
| `migrate.py --check-ids` | Nothing holds back the load | | Farmer IDs to fix |
| `migrate.py` (a load) | Everything in | Stopped early | Some households failed, or conflicts |
| `verify.py` | Every check passed | A check failed | |
| `health.py` | Green or amber | Couldn't measure | Red |
| `history.py` | Done | Couldn't run | Households left out, or a check failed |

## Run record

Copy for each run and fill in.

| | |
|---|---|
| Environment, date, who | |
| Registry staff-api image, migration image (3) | |
| Preflight (5) | |
| Gen2 farmers before, scheduler replicas (6) | |
| Dry run: exit code, notes (7) | |
| Check IDs: exit code, Farmer IDs fixed (8) | |
| Backups: where (9) | |
| Allocation stopped at (10) | |
| Reserve: counts (11) | |
| Load: exit code, time taken, failed households, tunnel drops (12) | |
| Verify, health: exit codes, anything red (13) | |
| History: exit codes, households left out (14) | |
| Allocation started at (15) | |
| Final health: exit code (16) | |
