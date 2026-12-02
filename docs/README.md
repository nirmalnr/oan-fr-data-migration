# Documentation

- [`runbooks/`](runbooks/) — how to run the migration on staging and production:
  [on a VM, with Docker](runbooks/vm-docker.md), or
  [as a Kubernetes Job](runbooks/kubernetes-job.md).

- [`reference.md`](reference.md) — how the migration behaves, in detail: Master
  Data, Farmer IDs, later changes, resuming, record history, the reports.

- [`migration-approach.md`](migration-approach.md) — proposed Gen 1 to Gen 2
  migration architecture, controls, verification strategy, and rollout plan.

- [`quality-assessment/`](quality-assessment/README.md) — how the quality of the
  migrated data is assessed and signed off: strategy, sample check and
  acceptance test.

Generated reports, logs, local fixtures, and archives are intentionally
excluded from Git history, except the invented examples in
`quality-assessment/examples/`.
