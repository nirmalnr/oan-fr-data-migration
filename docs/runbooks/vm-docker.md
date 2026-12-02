# Runbook: the migration on a VM, with Docker

Moves farmer profile (Gen1) into the Farmer Registry (Gen2) by running the
migration image with `docker run` on a Linux VM. Gen2's databases are reached
through a `kubectl port-forward` tunnel when they are only in the cluster (as
on OAN staging); Gen1 and Master Data directly. The settings are in one `.env`
file on the VM, and the reports are written to a folder next to it.

Use [the Kubernetes runbook](kubernetes-job.md) instead when the tunnel proves
too slow or keeps dropping in the rehearsal, or the migration should run inside
the registry's cluster.

Follow it top to bottom. Do all of it on **staging first** (part B), then on
production. Write down what each step printed in the [run record](#run-record)
at the end.

- [A. Prepare](#a-prepare)
- [B. Rehearse on staging](#b-rehearse-on-staging)
- [C. The load](#c-the-load)
- [D. When something goes wrong](#d-when-something-goes-wrong)
- [E. Later runs](#e-later-runs)
- [F. The results](#f-the-results)

## A. Prepare

Days before the load. Nothing here changes Gen1 or Gen2.

### A0. OAN staging, as deployed

From the deployment repository (`oan-helm`: `environments/staging/values/farmer.yaml`,
the farmer chart rendered with it, `environments/staging/endpoints.yaml`). Check
them against the cluster; production has no values in `oan-helm` yet, so find
its own.

| What | Staging |
|---|---|
| The registry's release, namespace | `farmer-registry`, namespace `farmer` |
| Postgres (every Gen2 database, no PgBouncer) | Service `commons-postgresql` in namespace `commons`, port 5432, **in the cluster only**: reached through the tunnel (A2) |
| The registry's database, user, password | `farmer_registry`, `farmer_registry_user`, Secret `farmer-registry` key `farmer-registry-db-user` (namespace `farmer`) |
| The ID generator's database, user, password | `farmer_registry_idgenerator`, `farmer_registry_idgenerator_user`, Secret `farmer-registry-idgenerator` key `farmer-registry-idgenerator-db-user` |
| Master Data API, public | `https://master-data.qa.oanstaging.com` |
| Keycloak token URL, public | `https://keycloak.qa.oanstaging.com/realms/staff/protocol/openid-connect/token` |
| The scheduler's Deployment, replicas | `farmer-registry-celery-beat-producer`, 1 |
| The registry's images | A private AWS ECR (account `379220350808`, `ap-south-1`) |
| How it is deployed | Rancher or Jenkins, by hand. No Argo CD: nothing changes the cluster by itself |
| Farmer profile (Gen1) | Not in `oan-helm`: ask Gen1's admins |

### A1. What you need

| What | From | For |
|---|---|---|
| A Linux VM with Docker, 2 CPUs and 4 GB of memory free, a few GB of disk, and `psql` | The infrastructure team | Everything below |
| From the VM: network access to Gen1's two databases, to Master Data and Keycloak (public on staging), and to the cluster's Kubernetes API (A7 checks it) | The infrastructure team | Everything below |
| `kubectl` on the VM, with: `pods/portforward` on the Postgres in namespace `commons` (the tunnel); `get` on the two Secrets in A0 (or the passwords from the admins); `patch` on the scheduler's Deployment (A6, C4, C9) | The cluster's admins | A2, A4, C4, C9 |
| Pull access to the registry's own images (staging: ECR), and a machine to build on (the VM itself is fine) | The cluster's admins | A3 |
| Farmer profile's database: host, port, name, a **read-only** user | Gen1's admins | `SOURCE_DSN` |
| Farmer profile's audit database (its change log; Odoo's `log_db.db.*` system parameters say where): host, port, name, a read-only user | Gen1's admins | `AUDIT_DSN` |
| The registry's database: host, port, name, user. **Postgres directly**, not PgBouncer | The registry's Helm values or admins | `TARGET_DSN` |
| The ID generator's database: host, port, name, a user with `SELECT`, `INSERT`, `UPDATE` on `id_pool_farmer` | The same | `IDGEN_DSN` |
| Master Data: API URL, Keycloak token URL, the registry's client ID and secret | The registry's Helm values (`global.masterDataApiUrl`, `global.masterDataTokenUrl`, `global.authClientId`) | `MDS_*` |
| A way to take and restore backups of the registry's and the ID generator's databases | The database admins | C3, D2 |
| A time window when nobody uses Gen2 | The project | C |

**Why a tunnel.** The tunnel opens the shared Postgres, which holds every
registry's data, to the VM: the admins may prefer to grant it only for the
window. A Postgres the VM reaches directly (a production one outside the
cluster, say) needs no tunnel: use its address in A4 and skip the tunnel in A2.
Never ask for Postgres to be exposed publicly.

### A2. The folder on the VM

```sh
mkdir -p ~/farmer-migration/out && cd ~/farmer-migration
git clone <this repository> code && git -C code checkout <the commit you run>
```

Every command below runs in `~/farmer-migration`. Run them in `tmux` (or
`screen`): a load takes a while, and a dropped SSH connection then doesn't
matter. `tmux new -s migration` to start, `tmux attach -t migration` to come
back.

**The tunnel** to Gen2's Postgres, in a tmux window of its own (`Ctrl-b c`).
It starts again by itself when it drops; leave it running through the whole
run, and stop it with `Ctrl-c` twice when done:

```sh
while true; do
  kubectl -n commons port-forward --address 127.0.0.1 svc/commons-postgresql 15432:5432
  echo "tunnel dropped at $(date -u +%H:%M:%S), restarting"; sleep 2
done
```

Both Gen2 databases are on that Postgres, so it serves `TARGET_DSN` and
`IDGEN_DSN`, at `localhost:15432`.

The helpers. Paste them into another tmux window:

```sh
export IMAGE=<the migration image from A3>
export NS=farmer                           # the registry's namespace (A0)

# Run one step, show its exit code. Its folder of reports is in ./out.
# --network host: the container reaches the tunnel at localhost.
#   run_step migrate.py --check-ids
run_step() {
  docker run --name farmer-migration --network host --env-file .env -v "$PWD/out:/out" "$IMAGE" "$@"
  echo "exit code: $?"
  docker rm farmer-migration > /dev/null
}

# One SQL statement on a database from .env.
#   sql TARGET_DSN "SELECT count(*) FROM g2p_register_farmers"
sql() {
  psql "$(grep "^$1=" .env | cut -d= -f2- | sed 's/+psycopg2//')" -X -At -c "$2"
}
```

`--name farmer-migration` means only one step runs at a time: a second
`run_step` refuses while one is running.

### A3. Build the image

The image must be built on **the staff-api image the registry runs now**: the
migration writes through that image's models. Find it (or ask the cluster's
admins):

```sh
kubectl -n "$NS" get deploy -o custom-columns=NAME:.metadata.name,IMAGE:.spec.template.spec.containers[*].image | grep -i staff
```

Build on it, on the VM. For ECR, sign in first:
`aws ecr get-login-password --region ap-south-1 | docker login --username AWS --password-stdin 379220350808.dkr.ecr.ap-south-1.amazonaws.com`.

```sh
docker pull <the staff-api image above>
docker build --build-arg REGISTRY_IMAGE=<the staff-api image above> -t farmer-profile-migration:<tag> code
export IMAGE=farmer-profile-migration:<tag>
```

Write both images in the run record. If the registry is upgraded before the
load, build again on the new one.

### A4. `.env`

```sh
cp code/.env.example .env
chmod 600 .env
```

Fill in `SOURCE_DSN`, `AUDIT_DSN`, `TARGET_DSN`, `IDGEN_DSN` and the four
`MDS_*`, with the addresses the VM reaches. One `NAME=value` per line, no
quotes around the value. Leave the "Local runs only" lines commented out.

On staging (A0), with the tunnel:

```
TARGET_DSN=postgresql+psycopg2://farmer_registry_user:<password>@localhost:15432/farmer_registry
IDGEN_DSN=host=localhost port=15432 dbname=farmer_registry_idgenerator user=farmer_registry_idgenerator_user password=<password>
MDS_API_URL=https://master-data.qa.oanstaging.com
MDS_TOKEN_URL=https://keycloak.qa.oanstaging.com/realms/staff/protocol/openid-connect/token
```

The two passwords are in the registry's Secrets. To read one, without it
showing in your shell's history:

```sh
kubectl -n "$NS" get secret farmer-registry -o jsonpath='{.data.farmer-registry-db-user}' | base64 -d; echo
kubectl -n "$NS" get secret farmer-registry-idgenerator -o jsonpath='{.data.farmer-registry-idgenerator-db-user}' | base64 -d; echo
```

The registry's user owns its tables; ask the admins whether the ID generator's
user may be used, or for one with `SELECT`, `INSERT`, `UPDATE` on
`id_pool_farmer` only. `MDS_CLIENT_ID` and `MDS_CLIENT_SECRET`: from the admins
(the registry's `global.authClientId` and its Keycloak secret).

A password with `@`, `:` or `/` in it must be written `%40`, `%3A`, `%2F` in
`TARGET_DSN` (a URL). In the others, quote it inside the value:
`password='p@ss word'`.

`.env` holds every password: keep it `chmod 600`, and delete it from the VM
when the migration is done.

### A5. Nothing to edit

There is no manifest: the image, `.env` and the step's arguments are all a
`docker run` needs.

### A6. The registry's scheduler

Gen2 gives farmer numbers from a scheduled job,
`functional_id_allocation_beat_producer`, in the registry's Celery beat
Deployment (staging: `farmer-registry-celery-beat-producer`, 1 replica). The
load pauses it. Check its name and replicas:

```sh
kubectl -n "$NS" get deploy | grep -i beat
export BEAT=<its name>                      # staging: farmer-registry-celery-beat-producer
kubectl -n "$NS" get deploy "$BEAT" -o jsonpath='{.spec.replicas}{"\n"}'
```

Write the replicas in the run record. If you may not scale it, the cluster's
admins do C4 and C9 for you, at your call. **To confirm with them:** that
scaling it to 0 for the window is acceptable (it pauses every scheduled job of
the registry). Nothing scales it back by itself on OAN (no Argo CD), but an
upgrade of the registry's release from Rancher or Jenkins would: agree that
there is none during the window.

### A7. Preflight

Checks, from the VM, that every database and Master Data can be reached. It
reads only:

```sh
run_step preflight.py
```

Every line should say `OK`, and the exit code 0. A `FAILED` line says what went
wrong: a host the VM can't reach, a wrong password, a missing table. A
`FAILED` for `TARGET_DSN` and `IDGEN_DSN` both, with `connection refused` on
port 15432: the tunnel isn't running.

### A8. Gen2 as the migration expects it

The first load assumes Gen2 has **no farmers of its own** and gives
**10-digit farmer numbers**:

```sh
sql TARGET_DSN "SELECT count(*) FROM g2p_register_farmers"
sql IDGEN_DSN "SELECT length(id_value), status, count(*) FROM id_pool_farmer GROUP BY 1, 2 ORDER BY 1, 2"
```

The first should be 0 (preflight showed it too). In the second, every number
should have 10 digits. If not, stop: these are set when Gen2 is deployed, not
by the migration.

## B. Rehearse on staging

Do all of part C on staging, with a recent copy of Gen1's two databases. It
shows, before production:

- that the steps work from this VM, end to end;
- how long each step takes: plan the production window from it;
- what the reports flag: problems in Gen1 to fix before the real load
  (`farmer-ids.csv`, the issues, failed households).

Then restore staging's registry, if it should be empty again (D2), point `.env`
at production, run A7 and A8 again, and do part C on production.

## C. The load

One sitting. Steps C4 to C9 are one window: Gen2's scheduled jobs are paused
throughout, and farmers without a Farmer ID have a `TEMP-` placeholder until
C9.

### C1. Try it

```sh
run_step migrate.py --limit 100 --dry-run
```

Exit code 0. Nothing is kept. Look at the report (F1): its issues (`dropped`: a value not in Master Data, left
empty) are what the real load will do to these
100 farmers.

### C2. Check the Farmer IDs

```sh
run_step migrate.py --check-ids
```

- Exit code 0: go on.
- Exit code 3: `farmer-ids.csv` (F1) lists Farmer IDs that would hold back the
  load (`holds_back_the_load` = `yes`): repeated, someone else's in Gen2, or not
  `FR-` and the person's `unique_id`. Have them fixed in Gen1, then run C2
  again.

Rows with `holds_back_the_load` = `no` are Farmer IDs of another shape,
carried over as they are: worth telling Crop and Livestock about.

### C3. Before the window

- Nobody uses Gen2 from now until C10, and nobody upgrades the registry's
  release (Rancher, Jenkins): it would start the scheduler again. Decide whether Gen1 is frozen too: if
  it isn't, what changes during the load comes with the next run (part E).
- **Back up** the registry's database and the ID generator's database, with
  the database admins' usual tool. These are the way back (D2). Write where
  they are in the run record. OAN's own practice is a `pg_dump` of each
  database (`oan-helm` `docs/commons-upgrades.md`); staging's Postgres was
  killed during dumps while its memory limit was 1 GiB (it is 8 GiB now).

### C4. Pause Gen2's number allocation

```sh
kubectl -n "$NS" scale deploy "$BEAT" --replicas=0
```

Then wait until no number is being given out. Repeat until it prints 0:

```sh
sql TARGET_DSN "SELECT count(*) FROM g2p_functional_id_generation_queue WHERE id_allocation_status = 'PROCESSING'"
```

### C5. Reserve the Gen1 numbers

```sh
run_step migrate.py --reserve-ids --allocation-paused
```

Exit code 0. The log ends with the counts: numbers added as `TAKEN`, numbers
that were `AVAILABLE` and are now `TAKEN`, numbers already `TAKEN`. To see them
first without keeping anything, run it with `--dry-run` added.

### C6. Load

```sh
run_step migrate.py --all --batch-size 500
```

| Exit code | Meaning | What to do |
|---|---|---|
| 0 | Every household is in | Go on |
| 3 | The rest is in; some households failed (or, on a later run, are conflicts) | Look at the sheet Failed households (F1). Fix them in Gen1 and run C6 again: only they are tried again. Or go on and fix them in a later run |
| 1 | It stopped: the end of its log says why (a database away, a missing column, too many failures, a refusal) | Fix the cause and run C6 again: what is in is skipped |

A load that refuses at the start ("not reserved in Gen2's ID generator")
wrote nothing: do C4 and C5, then C6 again.

To stop it: Ctrl-C, or from another terminal
`docker stop -t 120 farmer-migration`. It finishes its batch and writes its
reports (up to two minutes). C6 again goes on from there.

### C7. Check the load

```sh
run_step verify.py
run_step health.py
```

- `verify.py`: exit code 0. 1 means a check failed: see `verify-report.xlsx`.
- `health.py`: exit code 0 (green or amber). 3 means something is red, which
  blocks sign-off: `health-report.xlsx`, explained sheet by sheet in
  [reading-the-reports.md](../quality-assessment/reading-the-reports.md).

### C8. Record history

```sh
run_step history.py plan
run_step history.py apply
run_step history.py validate
```

`plan` writes nothing: it says what `apply` will do. `apply` can be run again
safely. `validate`: exit code 0. Its `left-out.csv` lists households left out,
and why.

### C9. Start the allocation again

```sh
kubectl -n "$NS" scale deploy "$BEAT" --replicas=<the replicas from A6>
```

Gen2 now gives a number to every farmer without a Farmer ID, and computes the
completion scores. Follow the queues until nothing is waiting:

```sh
sql TARGET_DSN "SELECT id_allocation_status, count(*) FROM g2p_functional_id_generation_queue GROUP BY 1"
sql TARGET_DSN "SELECT compute_status, count(*) FROM g2p_completion_score_computation_queue GROUP BY 1"
```

### C10. Check again

```sh
run_step health.py
```

Nothing red. Run health now shows the numbers given out and the scores
computed. Gen2 can be used.

## D. When something goes wrong

### D1. Stopping inside the window

Whatever happens between C4 and C9, **do C9 before you walk away**: the
registry's scheduled jobs stay paused until you do. Loaded farmers without a
Farmer ID then get their numbers; the rest of the load can follow later (C6
goes on where it stopped). Numbers reserved in C5 stay reserved, which is
harmless.

### D2. Going back

The migration has no undo. To put Gen2 back as it was, restore the registry's
database and the ID generator's database from the backups of C3, both, then do
C9. Restoring loses everything written to them since the backups, which is why
nobody uses Gen2 in the window.

### D3. Common problems

| Seen | Cause | What to do |
|---|---|---|
| `FAILED ... could not connect` in preflight | The VM can't reach that database | Open the network path, or use an address the VM reaches |
| `FAILED MDS_API_URL ...` in preflight | The VM can't reach Master Data or Keycloak, or the client secret is wrong | An address the VM reaches (A1); check the secret |
| A step ends with `server closed the connection unexpectedly` or `connection refused`, and the tunnel's window says `tunnel dropped` | The tunnel dropped mid-step, and wasn't back within the migration's few retries. What the step wrote is kept up to its last batch | Wait for the tunnel to be back, then run the step again: a load goes on where it stopped. If it keeps dropping, use [the Kubernetes runbook](kubernetes-job.md) |
| `The container name "/farmer-migration" is already in use` | A step is running, or one ended without `docker rm` | `docker ps -a`: wait for it, or `docker rm farmer-migration` if it has ended |
| `another migration run is active` | One run at a time, from anywhere | Wait for it |
| `IDGEN_DSN is not set` / `not reserved in Gen2's ID generator` | C5 was skipped, or `.env` has no `IDGEN_DSN` | C4, C5, then C6 |
| `--reserve-ids` asks for `--allocation-paused`, or says rows are `PROCESSING` | Allocation isn't paused yet | C4, wait, C5 |
| `would write over it. Remove those requests first` | A farmer with a Farmer ID also waits for a number in Gen2's queue | Remove those queue rows, then `run_step migrate.py --finalize-only` |
| `was migrated from another farmer profile database` | `SOURCE_DSN` points at another Gen1 than the last run | Check it. If it is the same data, add `--accept-source <uuid>` as the message says |
| `SchemaMismatch` | The image was built on another registry version than the one running | A3 again, on the running image |

## E. Later runs

While Gen1 is still used, the same steps bring its changes into Gen2: what is
new is added, what changed is written over, what is gone is set inactive.
Before each, check the registry's image hasn't changed (A3), then:

| Step | What differs |
|---|---|
| A7 | Preflight |
| C2 | Also finds a new Farmer ID that another farmer has in Gen2 |
| C3, C4, C5 | Back up, pause, reserve: reserves the numbers Gen1 gave since. Without it, the load refuses as soon as there is one |
| C6 | Ends with exit code 3 when households are **conflicts**: changed in Gen1 and edited in Gen2 since. Nothing of them is touched. For each, decide, then `run_step migrate.py --resolve household-12` (keep Gen2 as it is) or `run_step migrate.py --overwrite household-12` (write Gen1 over it) |
| C7 | `verify.py`, `health.py` |
| C8 | Only `history.py apply`, then `history.py validate`: the changes Gen1 logged since become versions |
| C9, C10 | Start the allocation again, `health.py` |

## F. The results

### F1. Where the files are

Every step writes a folder in `~/farmer-migration/out`, named
`<UTC time>-<program>`: its log, `summary.txt`, and the step's reports. The
newest is `ls -t out | head -1`. Copy them off the VM with `scp -r`.

| File | From | Holds |
|---|---|---|
| `migration-report.xlsx` | `migrate.py` | Summary, failed households, conflicts, what was updated or set inactive, every issue |
| `farmer-ids.csv` | `--check-ids` | The Farmer IDs to look at |
| `verify-report.xlsx`, `differences.csv` | `verify.py` | The checks, and every value that differs from Gen1 |
| `health-report.xlsx` | `health.py` | Counts only: green, amber, red |
| `left-out.csv` | `history.py` | Households whose history was left out, and why |

`migration-report.xlsx`, the CSV files and the logs hold personal data: keep
them where the data may be kept, and delete them from the VM when done. What
each sheet means:
[reading-the-reports.md](../quality-assessment/reading-the-reports.md).

### F2. Exit codes

| Program | 0 | 1 | 3 |
|---|---|---|---|
| `preflight.py` | Everything reached | Something not reached | |
| `migrate.py --check-ids` | Nothing holds back the load | | Farmer IDs to fix |
| `migrate.py` (a load) | Everything in | Stopped early | Some households failed or are conflicts |
| `verify.py` | Every check passed | A check failed | |
| `health.py` | Green or amber | Couldn't measure | Red |
| `history.py` | Done | Couldn't run | Households left out, or a check failed |

## Run record

Copy this for each run and fill it in.

| | |
|---|---|
| Environment, date, who | |
| Registry staff-api image (A3) | |
| Migration image (A3) | |
| Beat deployment and replicas (A6) | |
| Preflight (A7) | |
| Gen2 farmers before (A8) | |
| C1 dry run: exit code, notes | |
| C2 check-ids: exit code, Farmer IDs to fix | |
| C3 backups: where | |
| C4 paused at | |
| C5 reserve: counts | |
| C6 load: exit code, time taken, failed households | |
| C7 verify / health: exit codes, anything red | |
| C8 history: exit codes, households left out | |
| C9 resumed at | |
| C10 health: exit code | |
