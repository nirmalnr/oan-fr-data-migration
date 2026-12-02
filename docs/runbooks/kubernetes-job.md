# Runbook: the migration as a Kubernetes Job

Moves farmer profile (Gen1) into the Farmer Registry (Gen2). Each step runs
the migration image once, as a Job in the registry's namespace, so it reaches
Gen2's databases and Master Data from inside the cluster.

- You set the environment once (step 1). After that, every command is copied
  as it is: nothing to edit.
- The values below are **OAN staging's**, read from `oan-helm`. For
  production, change step 1 only.
- Do it all on staging first, with a recent copy of Gen1. That rehearsal tells
  you how long the window must be, and what to fix in Gen1 before production.

**Contents:** [Before you start](#before-you-start) ·
[Setup](#setup) (steps 1–6) · [The load](#the-load) (steps 7–16) ·
[Getting the reports](#getting-the-reports) · [Later runs](#later-runs) ·
[If something goes wrong](#if-something-goes-wrong) ·
[Exit codes](#exit-codes) · [Run record](#run-record)

## Before you start

| You need | From |
|---|---|
| `kubectl` on your machine, in the registry's namespace: create Jobs, Pods and Secrets, read Secrets, scale Deployments | The cluster's admins |
| `docker`, `aws`, `python3`, and pull and push access to the image registry (staging: AWS ECR, account `379220350808`, `ap-south-1`) | The cluster's admins |
| Gen1's database and its audit database (the change log): host, port, name, a **read-only** user, reachable **from the cluster** | Gen1's admins |
| A way to back up and restore Gen2's two databases | The database admins |
| A window when nobody uses Gen2, and nobody upgrades the registry from Rancher or Jenkins | The project, the cluster's admins |
| Agreement that the registry's scheduler is stopped for the window: it pauses every scheduled job of the registry | The cluster's admins |

## Setup

Once per environment, days before the load. Nothing here changes Gen1 or
Gen2.

### 1. The environment

Paste into your terminal, filling in the `<...>`. Paste it again in every new
terminal.

```sh
cd <a checkout of this repository, at the commit you run>

# OAN staging (oan-helm, environments/staging). For production, change these.
export NS=farmer                                                  # the registry's namespace
export BEAT=farmer-registry-celery-beat-producer                  # the registry's scheduler
export BEAT_REPLICAS=1                                            # its replicas, checked in step 6
export PG=commons-postgresql.commons.svc.cluster.local            # Gen2's Postgres, from inside the cluster
export MDS_API_URL=http://commons-services-master-data-api.commons.svc.cluster.local
export MDS_TOKEN_URL=https://keycloak.qa.oanstaging.com/realms/staff/protocol/openid-connect/token
export MDS_CLIENT_ID=commons-services-staff-portal                # the registry's own Master Data client
export ECR=379220350808.dkr.ecr.ap-south-1.amazonaws.com
export IMAGE=$ECR/<repository>/farmer-profile-migration:<tag>    # the image built in step 3
```

### 2. The helpers

Paste into the same terminal:

```sh
# Run one step as a Job, follow its log, print its exit code.
#   run_step '["migrate.py", "--check-ids"]'
run_step() {
  kubectl -n "$NS" delete job farmer-profile-migration --ignore-not-found --wait
  sed -e "s|^\( *\)args: .*|\1args: $1|" \
      -e "s|^\( *\)image: .*|\1image: $IMAGE|" \
      -e "s|value: http://commons-services-master-data-api.*|value: $MDS_API_URL|" \
      -e "s|value: https://KEYCLOAK/.*|value: $MDS_TOKEN_URL|" \
      -e "s|value: REGISTRY_CLIENT_ID|value: $MDS_CLIENT_ID|" \
      deploy/job.yaml | kubectl -n "$NS" apply -f -
  kubectl -n "$NS" logs -f job/farmer-profile-migration --pod-running-timeout=10m
  sleep 5
  echo "exit code: $(kubectl -n "$NS" get pods -l job-name=farmer-profile-migration \
    -o jsonpath='{.items[0].status.containerStatuses[0].state.terminated.exitCode}')"
}

# One SQL statement, read-only, on a database of the migration's secret.
#   sql TARGET_DSN "SELECT count(*) FROM g2p_register_farmers"
sql() {
  dsn=$(kubectl -n "$NS" get secret farmer-profile-migration -o jsonpath="{.data.$1}" | base64 -d | sed 's/+psycopg2//')
  kubectl -n "$NS" run "sql-$RANDOM" --rm -i --quiet --restart=Never --image=postgres:15-alpine \
    --env="DSN=$dsn" --env="PGOPTIONS=-c default_transaction_read_only=on" \
    -- sh -c 'psql "$DSN" -X -At -c "$1"' sh "$2"
}

# A value of a Secret in the namespace.
secret() { kubectl -n "$NS" get secret "$1" -o jsonpath="{.data.$2}" | base64 -d; }
```

`run_step` fills `deploy/job.yaml` with step 1's values and the step's
arguments, and applies it. The file itself is never edited.

### 3. Build the image

The image must be built on **the staff-api image the registry runs now**: the
migration writes through that image's models.

```sh
REGISTRY_IMAGE=$(kubectl -n "$NS" get deploy -o jsonpath='{range .items[*]}{.spec.template.spec.containers[0].image}{"\n"}{end}' | grep /staff-api)
echo "$REGISTRY_IMAGE"

aws ecr get-login-password --region ap-south-1 | docker login --username AWS --password-stdin "$ECR"
docker build --build-arg REGISTRY_IMAGE="$REGISTRY_IMAGE" -t "$IMAGE" .
docker push "$IMAGE"
```

**Go on when** `echo` printed one image and the push succeeded. Write both
images in the run record.

**If** the registry is upgraded before the load, build again.

### 4. The secret

Gen2's passwords come from the registry's own Secrets, without being shown.
Gen1's you type in.

```sh
REG_PW=$(secret farmer-registry farmer-registry-db-user | python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.stdin.read(), safe=""))')
IDGEN_PW=$(secret farmer-registry-idgenerator farmer-registry-idgenerator-db-user)

kubectl -n "$NS" create secret generic farmer-profile-migration \
  --from-literal=SOURCE_DSN="host=<gen1 db host> port=5432 dbname=<gen1 db> user=<read-only user> password='<...>'" \
  --from-literal=AUDIT_DSN="host=<audit db host> port=5432 dbname=<audit db> user=<read-only user> password='<...>'" \
  --from-literal=TARGET_DSN="postgresql+psycopg2://farmer_registry_user:$REG_PW@$PG:5432/farmer_registry" \
  --from-literal=IDGEN_DSN="host=$PG port=5432 dbname=farmer_registry_idgenerator user=farmer_registry_idgenerator_user password='$IDGEN_PW'" \
  --from-literal=MDS_CLIENT_SECRET="$(secret commons-services-staff-portal client_secret)"
unset REG_PW IDGEN_PW
```

To change it later: `kubectl -n "$NS" delete secret farmer-profile-migration`,
then create it again.

### 5. Preflight

```sh
run_step '["preflight.py"]'
```

It reads only. **Go on when** every line says `OK` and the exit code is 0.

**If** a line says `FAILED`, it says why: a host the cluster can't reach (for
Gen1, the network must be opened), a wrong password, a missing table.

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
Whatever happens in it, **do step 15 before you leave**.

### 7. Dry run

```sh
run_step '["migrate.py", "--limit", "100", "--dry-run"]'
```

Nothing is kept. **Go on when** the exit code is 0 and the report holds no
surprise ([Getting the reports](#getting-the-reports)): its issues are what the
load will do to these 100 farmers, e.g. `dropped`, a value Master Data doesn't
have, left empty.

### 8. Check the Farmer IDs

```sh
run_step '["migrate.py", "--check-ids"]'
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
run_step '["migrate.py", "--reserve-ids", "--allocation-paused"]'
```

Marks every Gen1 farmer number `TAKEN` in Gen2's ID generator, so Gen2 never
gives it to someone else. **Go on when** the exit code is 0. The log ends with
the counts: write them in the run record.

### 12. Load

```sh
run_step '["migrate.py", "--all", "--batch-size", "500"]'
```

| Exit code | Meaning | Then |
|---|---|---|
| 0 | Every household is in | Go on |
| 3 | The rest is in; some households failed | Go on, and fix them in Gen1 for a later run (sheet Failed households). Or fix them now and run step 12 again: only they are tried again |
| 1 | It stopped: the end of its log says why | Fix the cause and run step 12 again: what is in is skipped |

To stop it: `kubectl -n "$NS" delete job farmer-profile-migration`. It
finishes its batch first (up to two minutes). Step 12 again goes on from
there.

### 13. Check the load

```sh
run_step '["verify.py"]'
run_step '["health.py"]'
```

**Go on when** `verify.py` exits 0, and `health.py` exits 0 (green or amber).

**If** `verify.py` exits 1, a check failed: `verify-report.xlsx`. If
`health.py` exits 3, something is red and blocks sign-off: `health-report.xlsx`,
explained in [reading-the-reports.md](../quality-assessment/reading-the-reports.md).
Decide with the project whether to go on, or go back
([If something goes wrong](#if-something-goes-wrong)).

### 14. Record history

```sh
run_step '["history.py", "plan"]'
run_step '["history.py", "apply"]'
run_step '["history.py", "validate"]'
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
run_step '["health.py"]'
```

**Done when** the exit code is 0: nothing red, the numbers given out and the
scores computed. Gen2 can be opened again.

## Getting the reports

Every step writes a folder on the Job's volume, `<UTC time>-<program>`, with
its log, `summary.txt` and its reports. Copy them all to `./migration-runs`,
between steps:

```sh
kubectl -n "$NS" run migration-files --restart=Never --image=busybox:1.36 --overrides='
{"spec": {"containers": [{"name": "files", "image": "busybox:1.36", "command": ["sleep", "3600"],
  "volumeMounts": [{"name": "runs", "mountPath": "/out"}]}],
  "volumes": [{"name": "runs", "persistentVolumeClaim": {"claimName": "farmer-profile-migration-runs"}}]}}'
kubectl -n "$NS" wait --for=condition=ready pod/migration-files
kubectl -n "$NS" cp migration-files:/out ./migration-runs
kubectl -n "$NS" delete pod migration-files
```

| File | Step | Holds |
|---|---|---|
| `migration-report.xlsx` | 7, 12 | Summary, failed households, conflicts, what was updated or set inactive, every issue |
| `farmer-ids.csv` | 8 | The Farmer IDs to look at |
| `verify-report.xlsx`, `differences.csv` | 13 | The checks, and every value that differs from Gen1 |
| `health-report.xlsx` | 13, 16 | Counts only: green, amber, red |
| `left-out.csv` | 14 | Households whose history was left out, and why |

The reports, CSV files and logs hold personal data (`health-report.xlsx`
excepted): keep them where that data may be kept.

## Later runs

While Gen1 is still used, the same steps bring its changes: new records added,
changed values written over, removed records set inactive. Each time:

1. Steps 1–2 in a new terminal. If the registry was upgraded since, step 3.
2. Steps 5, 8, 9, 10, 11 (it reserves the numbers Gen1 gave since: without it,
   the load refuses).
3. Step 12. Exit code 3 can now also mean **conflicts**: households changed in
   Gen1 and edited in Gen2 since, left untouched (sheet Conflicts). For each,
   decide, then:
   ```sh
   run_step '["migrate.py", "--resolve", "household-12"]'     # keep Gen2 as it is
   run_step '["migrate.py", "--overwrite", "household-12"]'   # write Gen1 over it
   ```
4. Step 13; of step 14 only `apply` and `validate`; steps 15, 16.

## If something goes wrong

**Inside the window, do step 15 before you leave.** The load can go on later:
step 12 resumes where it stopped. Numbers reserved in step 11 stay reserved,
which is harmless.

**To go back** to Gen2 as it was: stop the Job, restore both backups of step 9,
then step 15. The migration has no undo of its own.

| Seen | Cause | Do |
|---|---|---|
| Preflight: `FAILED SOURCE_DSN` or `AUDIT_DSN`, `could not connect` | The cluster can't reach Gen1 | Have the network opened, or use a copy of Gen1 the cluster reaches |
| Pod `ImagePullBackOff` | The cluster may not pull the image | The admins let the cluster's ECR role read its repository |
| Pod `Pending` | No room, or the volume is held | `kubectl -n "$NS" describe pod -l job-name=farmer-profile-migration` |
| `another migration run is active` | One run at a time | Wait for it, or delete its Job |
| `not reserved in Gen2's ID generator` | Step 11 was skipped | Steps 10, 11, then 12. Nothing was written |
| `--reserve-ids` refuses: rows `PROCESSING` | Allocation not stopped yet | Step 10, wait, step 11 |
| `would write over it. Remove those requests first` | A farmer with a Farmer ID also waits for a number in Gen2's queue | Remove those queue rows, then `run_step '["migrate.py", "--finalize-only"]'` |
| `was migrated from another farmer profile database` | `SOURCE_DSN` points at another Gen1 than last time | Check it. If it is the same data, add `"--accept-source", "<uuid>"` as the message says |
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

The Job shows `Failed` for anything but 0.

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
| Load: exit code, time taken, failed households (12) | |
| Verify, health: exit codes, anything red (13) | |
| History: exit codes, households left out (14) | |
| Allocation started at (15) | |
| Final health: exit code (16) | |
