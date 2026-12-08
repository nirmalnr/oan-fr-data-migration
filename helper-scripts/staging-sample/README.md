# staging_sample.py

Takes a sample of farmers from the Gen 1 production database, replaces their personal data, and writes it as one SQL file. Loading that file into the Gen 1 staging database gives staging real-shaped data to run the migration on, without real people in it.

## What it does

1. Picks some **units** at random. A unit is what the migration moves in one piece: a household with all its members, or a farmer in no household. Households that share a member are one unit.
2. Reads every row of those units from production: the farmers and households, their memberships, IDs, phone numbers, lands, crops and livestock, the enumerators who registered them, and the links between them (membership kinds, income sources, crop and livestock diseases). Members who were archived or left the household are included too.
3. Reads Gen 1's code lists in full: regions to kebeles, crops, seasons, diseases, livestock types, ID types and the other lists of [export-gen1-lists](../export-gen1-lists/).
4. Replaces the personal data (see below).
5. Writes `staging-sample.sql`. It changes nothing in production and sends nothing anywhere.

You then load the file into staging with `psql`. That is a separate step.

## Safety

- **Read only.** Production is read in one read-only transaction. Each query is stopped after 5 minutes (`--statement-timeout`) and never waits for a lock.
- **Light.** It reads the list of farmers and the household memberships once, to find the units, as the migration does. Then it reads the chosen units' rows by id, and each code list once.
- **Nothing unclassified leaves production.** Each column is either covered by a rule or safe by its Odoo field type (see "Rules" below). If it finds a column that is neither, or a link to a table it doesn't know, it stops before writing anything and names it.

## Requirements

- Python 3.10 or later, with `psycopg2` (`pip install psycopg2-binary`).
- A user that can read the Gen 1 tables on production. A read-only user is enough.
- `psql` to load the file into staging.

## Running it

First, see what it would do with every column. This reads only the structure, no values:

```bash
SOURCE_DSN="host=<host> port=5432 dbname=<gen1 database> user=<read-only user> password=<password>" python3 staging_sample.py --list-columns
```

Each column shows its rule and why. `?? needs a rule` marks a column that would stop the script, and `?? not a known list` marks a table that records link to and that the script doesn't know. Settle those (see "Rules"), then take the sample:

```bash
SOURCE_DSN="..." python3 staging_sample.py --units 10
```

| Option | What it does |
|---|---|
| `--units 10` | 10 random units |
| `--complete` | Picks the random units only among farmers with a household, a land and a crop |
| `--ids 12 40` | Also the units of these farmers (their Odoo ids), for cases you want in the sample |
| `--seed 7` | The same seed picks the same units again |
| `--out FILE` | Where to write it (default `staging-sample.sql`) |
| `--null-unknown` | Leaves columns without a rule, and links to tables it doesn't know, empty instead of stopping |
| `--strict-columns` | The load stops when staging lacks a column that holds data, instead of leaving that column out |
| `--statement-timeout` | How long a query on production may take (default `5min`) |

It prints what it took, table by table, and which links it left empty.

Then load it into staging:

```bash
psql -X -v ON_ERROR_STOP=1 -f staging-sample.sql "host=<staging host> dbname=<staging gen1 database> user=<user>"
```

## What is replaced

| Rule | Columns | What happens | Example |
|---|---|---|---|
| `name` | All names: English, Amharic and other, the household's name, the enumerator's name | Each word becomes a made-up word of the same length and script | `Abebe Kebede` → `Fmjzo Pclrsi`, `አበበ` → `ቻኅፆ` |
| `text` | Address, remarks, rejection and disabling reasons | The same, word by word | `bought from Kebede` → `kajynz kmpa Bpavcx` |
| `id` | National IDs, farmer number, land number, enumerator's user | Every digit and letter replaced; the shape kept | `FP-000123` → `MI-645515` |
| `hex` | ODK instance id | Hex digits replaced | `uuid:8f2a…` → `uuid:0ffd…` |
| `phone` | Phone numbers | The last 8 digits replaced, the prefix kept | `+251911223344` → `+251968435616` |
| `email` | Email | Each word replaced | `abebe.k@gmail.com` → `ujxcl.c@bkuik.bgg` |
| `birthdate` | Birth date | The year kept; the month and day made up | `1980-06-15` → `1980-05-08` |
| `coords` | GPS of the farmer and of the enumerator | Moved 2 to 8 km. 0 and empty kept | `8.98012` → `8.90835` |
| `polygon` | Land boundary | Every point moved by the same 2 to 8 km, so the shape is kept | |
| `json` | The ODK form's free-text answers (`additional_g2p_info`) | The text in it replaced, keys and numbers kept | |
| `null` | Sign-up tokens; who created or changed the record in Odoo | Left empty | |

Everything else is copied as it is: codes, dropdown answers, counts, areas, dates of the records, and Odoo's ids.

**The same value always gets the same replacement.** So the cases the migration has to handle are still there:

- A name that appears in several columns, such as a father's name that is the child's family name, is replaced the same way in all of them.
- A national ID shared by two farmers is still shared.
- `0911223344` and `+251911223344` are still the same number.
- A phone number that can't be read stays unreadable.

The replacements are keyed with a random secret that is used once and not kept, so they can't be reversed. To get the same replacements in two runs, give both the same secret in `SAMPLE_KEY`.

## Rules

Each column copied gets one of the rules in the table above, or `keep`. It is decided in this order:

1. **Written rules.** `RULES` in `staging_sample.py` lists them by table and column. These come first.
2. **Links.** A link to another table copied is kept. For a link to a row outside the sample, the link is left empty. A link to Odoo's own tables (users, companies, countries, tags) is left empty.
3. **The Odoo field type**, from Odoo's field table (`ir_model_fields`). Dropdowns, yes/no fields, numbers and dates are kept, unless the column's name suggests personal data (`phone`, `name`, `birth`, `national`, `latitude`, and similar).
4. **A code list's columns** are kept, unless their name suggests personal data.

A column none of these covers stops the script. To settle it, add a line to `RULES`, for example:

```python
"g2p_livestock_information": {..., "number_of_livestock": "keep"},
```

A table that records link to and that the script doesn't know also stops it. Add it to `LISTS` if it is a code list (copied in full), or to `NOT_COPIED` if it isn't (the links to it are left empty).

## Output

One SQL file, loaded in one transaction. If anything fails, nothing is kept. In order, it:

1. **Adds the code lists to staging where the id is missing.** For an id staging already has, it checks that the id stands for the same value: the same `code` where both have one, else the same English name. If not, the load stops and shows an example, because the sample's farmers would point at the wrong crop or kebele.
2. **Adds the enumerators** where staging doesn't have the id.
3. **Inserts the sample's records** with production's Odoo ids. If staging already has one of those ids, the load stops. Load it into a staging database without those records, for example a fresh one, or one whose farmers were removed.
4. **Inserts the links** between records and lists.
5. **Moves Odoo's id sequences** past the new rows, so Odoo can go on creating records.

**Staging may run an older Gen 1 than production.** The file works with what staging has:

- A column production has and staging doesn't is left out, and the load says so, for example `NOTICE: g2p_crop: staging has no column {code}: its data is left out`. With `--strict-columns`, the load stops instead.
- A column staging has and production doesn't gets staging's default value.

## What it doesn't cover

- **Documents and photos.** ID scans, farmer photos and land certificates are files in object storage, not rows. They are not copied.
- **Odoo's chatter and history**, and any table outside the ones listed under "What it does".
- **Odoo's ids are kept.** That way the migration treats the sample as it treats production. It also means someone who can open production can look up the real record from an id.
- **Land shapes are moved, not changed.** In principle a shape could be matched against satellite images.
- **Ages.** Only the month and day of birth are made up, so a recorded age can differ by a year from the one computed from the birth date.

## Tested

30 Nov 2026, on a throwaway Postgres. "Production" had foreign keys, Odoo's field table, livestock with types and diseases, translated names and a birth year of 20023. "Staging" was an older Gen 1: lists without `code`, a missing column, and one column production lacks.

- The script stopped on a free-text column, on an integer column named like a national ID, and on a link to an unknown table. It ran with `--null-unknown`.
- The file loaded into staging. The migration's own reader (`farmer_profile/source.py`) found the same units on both sides, and only the personal fields differed.
- Loading the file a second time stopped on the existing ids and kept nothing.
- A list id with another code in staging stopped the load. So did a missing column with `--strict-columns`.
