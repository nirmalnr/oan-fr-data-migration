# synthetic_gen1_documents.py

Makes up land certificates for the made-up Gen 1 farmers that [synthetic-gen1](../synthetic-gen1/) loads, so the migration has documents to move. It runs inside Odoo, because documents are files: the document store has to write them, wherever it keeps them (filesystem, or S3/MinIO as production).

## What Gen 1 has

The land certificate is the only document type in Gen 1's code. The ODK importer and the service provider portal both add it the same way (`g2p_odk_importer_ati`, `process_land_certificate`):

- a `storage.file` in the registry document store, tagged **Land Certificate**, on the farmer (`registrant_id`, so it is in the farmer's `supporting_documents_ids`);
- the land's `land_certificate` pointing at it.

In production they are photos of the paper certificate: in a sample of 6,415 lands, 4,903 (76%) had one, by file name 61% WebP, 39% JPEG and a few HEIC.

## What it makes

For each land of a made-up farmer (`res_partner.comment = 'synthetic: openg2p-data'`) that says a certificate was provided (`certficate_provided`) and has none yet:

- a 1600×1200 picture of a certificate with the holder, farmer ID, land ID, kebele, area and ownership, on grainy paper, slightly turned, and marked **SYNTHETIC** across it;
- saved as WebP or JPEG (60/40 by default), a few hundred KB like a phone photo;
- added as Gen 1 adds one: the tagged `storage.file` on the farmer and the land's `land_certificate`.

It goes through the ORM, so the document store writes the file, and Gen 1's change log logs each land's new certificate when it has a rule for lands. It doesn't queue WebSub updates for the subscribers (`ati_skip_websub_enqueue`). A land that already has a certificate is skipped, so it can be run again.

File names are lower case (`lnd-465-63414.webp`): `g2p_documents` serves `/storage.file/<slug>` only when the slug, which is lower case, starts with the file name, so an upper-case name is never found.

## How to run it

In the Odoo pod of the Gen 1 instance, with the same settings the running Odoo uses (on Kubernetes, `ODOO_RC` points at its config):

```bash
kubectl exec -i deploy/<odoo deployment> -- odoo shell -d <database> --no-http < synthetic_gen1_documents.py            # dry run
kubectl exec -i deploy/<odoo deployment> -- env APPLY=1 odoo shell -d <database> --no-http < synthetic_gen1_documents.py
```

The dry run says how many it would make, in which formats and how large, and writes nothing.

| Setting | What it does |
|---|---|
| `APPLY=1` | Write. Without it, a dry run |
| `SHARE=0.76` | Also give one to this share of lands that don't say one was provided (default 0) |
| `WEBP_SHARE=0.6` | Share saved as WebP, the rest JPEG |
| `SEED=1` | The same seed makes the same choices |
| `LIMIT=n` | At most n certificates |

## Finding and removing them

They are the `storage.file` rows tagged **Land Certificate** whose farmer is made up:

```sql
SELECT f.id, f.name, f.relative_path FROM storage_file f
  JOIN res_partner p ON p.id = f.registrant_id
 WHERE p.comment = 'synthetic: openg2p-data';
```

To remove them, clear the lands' `land_certificate` and delete the files through Odoo (`storage.file.unlink()`, then the storage cleanup job), so the document store deletes the objects too.

## Tested

1 Dec 2026, on a dev Gen 1 (Odoo 17, `g2p_ati` 17.0.1.5.0) with the document store on MinIO and a change log rule for lands: 175 certificates for the 175 made-up lands with `certficate_provided` (109 WebP, 66 JPEG, 82.5 MB), each linked to its own farmer and land, all 175 in the bucket, opened from the land form in the Gen 1 UI, and one change log entry per land (`land_certificate`).
