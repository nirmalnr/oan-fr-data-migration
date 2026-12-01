# synthetic_gen1.py

Makes up Gen 1 farmers, households, their records and their history, and writes them as one SQL file. Loading that file into a Gen 1 test database gives the migration and the history migration data to run on without copying anyone real, and without access to production.

The people come from [openg2p-data](https://github.com/OpenG2P/openg2p-data), OpenG2P's shared made-up population. The code list ids (kebeles, crops, seasons and so on) come from the database you load into, through [export-gen1-lists](../export-gen1-lists/).

## How to use it

1. **Get openg2p-data:**

   ```bash
   git clone --depth 1 https://github.com/OpenG2P/openg2p-data.git
   ```

2. **Export the code lists of the Gen 1 database you'll load into**, with [export-gen1-lists](../export-gen1-lists/). The file points at that database's list ids, so the lists must come from the same database:

   ```bash
   PGHOST=<host> PGPORT=5432 PGDATABASE=<Gen 1 test database> PGUSER=<user> PGPASSWORD=<password> ../export-gen1-lists/export_gen1_lists.sh gen1_lists
   ```

3. **Make the file:**

   ```bash
   python3 synthetic_gen1.py --openg2p-data openg2p-data --lists gen1_lists --messy 0.1
   ```

   It writes `synthetic-gen1.sql`, and `synthetic-gen1.cases.csv` when `--messy` puts problems in. It prints what it made, table by table.

4. **Load it**, giving the audit database for the change log (see "History" below):

   ```bash
   psql -X -v ON_ERROR_STOP=1 -v audit='host=<host> dbname=<Gen 1 audit database> user=<user>' -f synthetic-gen1.sql "host=<host> dbname=<Gen 1 test database> user=<user>"
   ```

   Without `-v audit=...` the farmers load and the change log is left out. The password can come from `PGPASSWORD` or `~/.pgpass`, for both databases.

5. **Run the migration** on it as on any Gen 1 database. `migrate.py --limit 50 --complete` picks the first 50 farmers with a household, a land and a crop.

| Option | What it does |
|---|---|
| `--openg2p-data DIR` | The openg2p-data clone |
| `--lists DIR` | The export-gen1-lists output folder |
| `--copies 5` | The people 5 times over, each copy with other first names and slightly different birth dates (about 500 people per copy) |
| `--region Amhara` | Only kebeles in this region (its name or code) |
| `--messy 0.1` | The share of people given a problem (default 0: none) |
| `--no-history` | No change log or update requests: only the records as they are |
| `--enumerators 6` | How many enumerators to make up |
| `--seed 1` | The same seed makes the same people and records |
| `--out FILE` | Where to write it (default `synthetic-gen1.sql`) |

## What it makes

From openg2p-data's 500 people in 100 households, plus 72 people in no household:

| Gen 1 table | What goes in it |
|---|---|
| `res_partner` | Each person, and each household (`is_group`). Names, gender, birth date and age, marital status, education, disability, phone, state (mostly approved, some draft, update requested or rejected with a reason), registration date, region, zone, woreda and kebele, GPS point, language, enumerator, ODK instance id. A household head also gets family size and counts. |
| `g2p_group_membership` and its kinds | Each person in their household, as Head, Wife - Head, Husband - Head, Son, Daughter or Other |
| `g2p_reg_id` | UID (`0000 0000 0000`) for most adults, FAN (16 digits) for some, a Farmer ODK ACK ID for each farmer |
| `g2p_phone_number` | The phone number, `+2519` and 8 digits |
| `g2p_hh_income_res_partner_rel` | Household income source, from the person's livelihood |
| `g2p_land_information` | openg2p-data's land plots: area, ownership type, certificate, year acquired, land use, soil fertility, how acquired, and a field shape near the farmer's home |
| `g2p_crop_information` | 1 to 3 crops for each farmer with land, a season, collection dates in both calendars, and some with crop diseases |
| `g2p_livestock_information` | openg2p-data's livestock, matched to Gen 1's livestock types by name, with a head count from its band |
| `g2p_enumerator` | 6 made-up enumerators (`--enumerators`) |
| `res_partner_change_request` | Update requests (see "History") |

A person is a farmer (`is_farmer` yes, with a farmer ID) when openg2p-data gives them land or livestock, or their livelihood is agriculture or livestock.

**Where they live.** Each household gets a random kebele from the lists, with its woreda, zone and region. Its GPS point is a random point inside that woreda's boundary from openg2p-data's Ethiopia pack (`packs/ETH/boundaries`), found by P-code or name. When the woreda isn't in the pack, the point is inside its zone, and failing that its region. The script prints how many points landed at each level.

**Values follow the database.** Fixed choices such as marital status are checked against `21_fixed_choices.csv`, and a value this Gen 1 doesn't offer is left empty. ID types, membership kinds and income sources are found by name, and left out when the lists don't have them.

## History

Gen 1 keeps two kinds of history, and the file has both:

- **The change log.** Gen 1's change tracking (`g2p_ati_change_tracking`) writes every change to a database of its own, the audit database: one row per change of one record in `g2p_change_log` (which record, who, when, and which request it was part of), and one row per field in `g2p_change_log_line` (the old and the new value).
- **Update requests.** An approved farmer can't be edited directly; changes go through an update request (`res_partner_change_request`, from `g2p_lock_unlock`) that a validator approves or rejects.

Each household's story:

| When | What's logged |
|---|---|
| Registration | Each record created (farmer, household, membership, IDs, phones, lands, crops, livestock), all in one request, by the superuser as an ODK import |
| While draft (1 in 4 households) | A staff edit of a farmer field |
| Approval or rejection | The state changing from draft, by a validator. A rejection also sets the reason. |
| After approval (approved farmers) | 0 to 3 changes, each one request: a farmer field changed through an approved update request (marital status, education, kebele, a name spelling, birth date, language, family size), a staff edit of a phone number, land area, ownership type, crop season or UID, or a new crop |
| Sometimes | A rejected update request (nothing changes), or a second phone number added at registration and deleted later (it's only in the log) |
| Update requested (those farmers) | The state changing from approved to update_requested, and a pending update request |

The history is made backwards from the records as they are: each change's old value is made up, its new value is what the record holds. So replaying the log always ends at what the farmer database holds.

**The log starts on 1 July 2024**, as a real log switched on after the first registrations would. Farmers registered before it have no registration or approval in the log, only the changes after it. The history migration treats them as approved before the log started.

**Values are written as Gen 1 writes them**: Odoo's `read()` values put into text columns by psycopg2. A lookup is `(12,Amhara)`, a list of ids `{3,4}`, empty is `false`, a date `2024-05-01`. The `*_text` columns of a many-to-many hold the names too, as `{"(1,Head)"}`.

**Users** are picked from the database at load time: the first two internal users as validator and staff, the first portal user as an agent (portal update requests), and the superuser for imports.

## Problems put in on purpose

With `--messy 0.1`, about 1 person in 10 gets one problem the migration has to handle:

| Case | What's wrong |
|---|---|
| `duplicate_person` | The same name, gender, birth date and UID as another person: one person registered twice |
| `shared_uid` | The UID of another, different person |
| `bad_phone` | A phone number that can't be read, such as `09-11` |
| `birth_year_typo` | A 5-digit birth year, such as `19831`. Postgres accepts it but Python can't read it, so the migration fails that unit |
| `no_gender` | No gender |
| `age_mismatch` | The recorded age doesn't match the birth date |
| `no_kebele` | A woreda but no kebele |
| `zero_land_area` | A land of 0 hectares |
| `fast_log` | A change logged as Gen 1's "fast" log does: without the old values |

They're listed in `<out>.cases.csv`, next to the SQL file, with each person's local id (see "Ids" below) and what was changed.

## Loading

The farmer part is loaded in one transaction. If anything fails, nothing of it is kept. In order, it:

1. **Checks the code lists.** Every list id the file uses must stand for the same name in this database, for example `g2p_crop` id 4 must be `Malt Barley` in both. If not, the load stops and shows an example. This happens when the lists were exported from another database.
2. **Takes new ids.** The file numbers its rows from 1. The load adds each table's highest id, so they never collide with what's there. The same file can be loaded more than once; each load adds new people.
3. **Inserts the rows.** The company is the database's first one, and the import source is `ODK` when the database has it. A column this database doesn't have is left out, and the load says so. Without `g2p_lock_unlock` installed, there's no `res_partner_change_request` table, and the update requests are left out with a notice.
4. **Moves Odoo's id sequences** past the new rows, so Odoo can go on creating records.
5. **Fills in what Odoo would.** Odoo sets some columns itself when it creates a record, and a load straight into the tables skips that. Without them the records are in the database but look wrong in Gen 1: searching by name finds nothing (the search reads `complete_name`), and a farmer shows no land totals. So the load sets, on the rows it added and only where the column is empty:
   - **Computed fields:** `complete_name`, the land totals by ownership type and `land_ownership` (as `g2p_ati` computes them from the lands), a household's member count, `partner_share`, and `phone_sanitized` on farmers and phones; a membership's `status` and `is_ended`.
   - **Defaults:** the time zone the other registrants have, and the values Odoo and the Gen 1 modules give a new partner (`db_import` `no`, `imported_record_state` `draft`, `has_finance_access` `no`, `eid` `New`, zero ranks and colour, and so on).
   - **The creator:** `create_uid` and `write_uid` on every row, as the superuser that the change log says imported them.

   A column this database doesn't have is skipped.

It says which `res_partner` ids it added. Then, with `-v audit=...`, psql connects to the audit database and loads the change log in a second transaction:

1. **Creates the audit tables** where they're missing, as Gen 1 does. An empty database is enough.
2. **Inserts the changes and their lines**, with ids after the highest there, the record ids the farmer load gave, and Gen 1's model and field ids (`ir_model`, `ir_model_fields`) from the farmer database.

If the change log fails, the farmers are already in. Load the file again into a fresh copy, or remove the farmers (below).

## Ids

- **Local ids.** A row's id in the file. After loading, a person's `res_partner` id is the local id plus the number the load prints (`local id n is id 961+n`).
- **Unique id and farmer ID.** Gen 1 requires `unique_id` to be unique, so the load makes it from the record's id: `8` and the id in 9 digits, for example `8000000362`. The farmer ID is `FR-` and the unique id.

## Finding and removing them

Every made-up person and household has `res_partner.comment` set to `synthetic: openg2p-data`:

```sql
SELECT id, name, farmer_id FROM res_partner WHERE comment = 'synthetic: openg2p-data';
```

To remove them, delete their records first (update requests, memberships, IDs, phones, lands, crops, livestock and the link tables), then the `res_partner` rows. The made-up enumerators have `enumerator_user_id` `enumerator001` and so on. In the audit database, the changes are those whose `res_id` is one of those records.

## What it doesn't make

- **Amharic and other-language names.** openg2p-data has English names only, so `first_name_amh` and the other non-English name fields are empty.
- **Ethiopian-style names.** Names come from openg2p-data as they are: English names, and in a few cases a name that doesn't match the person's gender. The family name is openg2p-data's last name, shared by the household. The grandfather's name is a made-up first name, the same for a household.
- **Photos and documents.** Files in object storage aren't rows, so none are made, and the log has no photo changes.
- **Every field in the log.** A registration logs the fields the history migration reads, not all of Odoo's fields.
- **Free-text land fields.** Land use, soil fertility and how the land was acquired are free text in Gen 1. The values are a few plausible words, not what enumerators actually typed.
- **Land sizes** are openg2p-data's (about 1 to 8 hectares), larger than most Ethiopian holdings.

## Tested

1 Dec 2026, on a copy of the local Gen 1 staging database (`socialregistry_staging`, 24 kebeles), with lists exported from it:

- 500 people, 100 households and 72 people in no household loaded in about a second. 2,500 people (`--copies 5`) loaded on top of two earlier loads of the same file, with no clash of ids or unique ids.
- Most GPS points fell in their woreda's boundary; the rest in their zone or region.
- The migration's own reader (`farmer_profile/source.py`) read every unit made, with its households, IDs, phones, incomes, lands, crops, region-to-kebele names, language, import source and enumerator. Only the units with a `birth_year_typo` failed, one each, as they should.
- A crop renamed in the database stopped the load, and nothing was kept.
- History, with a `res_partner_change_request` table added (staging has no `g2p_lock_unlock`) and an empty audit database: the file loaded twice, each time with new ids in both databases. About 2,900 changes, 20,000 field lines and 100 update requests per load. Without `-v audit` the farmers loaded and the change log was left out; without the update request table they were left out with a notice.
- What Odoo fills in: 1 Dec 2026, on a copy of a dev Gen 1 database (Odoo 17, `g2p_ati` 17.0.1.5.0). The same file was loaded there and, without this step, into the dev database itself, where Odoo then recomputed every stored computed field of the made-up records. On all 600 records, the load's values matched Odoo's for every column it sets, and on all phones and memberships. Name search found them in the Gen 1 UI. The only difference was `age_int`, which the file sets as the age on the registration date and Odoo recomputes as the age today.
- Replaying the log forward with the history migration's `gen1_log.parse` ended at the farmer database's value for all 35,670 logged values, and every full change's old value was the value before it. The history migration's `history.Unit` found each farmer's approval and undid every change group; the only lines it couldn't use were the `fast_log` ones, as expected.
