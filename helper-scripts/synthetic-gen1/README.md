# synthetic_gen1.py

Makes up Gen 1 farmers, households and their records, and writes them as one SQL file. Loading that file into a Gen 1 test database gives the migration data to run on without copying anyone real, and without access to production.

The people come from [openg2p-data](https://github.com/OpenG2P/openg2p-data), OpenG2P's shared made-up population. The code list ids (kebeles, crops, seasons and so on) come from the database you load into, through [export-gen1-lists](../export-gen1-lists/).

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

A person is a farmer (`is_farmer` yes, with a farmer ID) when openg2p-data gives them land or livestock, or their livelihood is agriculture or livestock.

**Where they live.** Each household gets a random kebele from the lists, with its woreda, zone and region. Its GPS point is a random point inside that woreda's boundary from openg2p-data's Ethiopia pack (`packs/ETH/boundaries`), found by P-code or name. When the woreda isn't in the pack, the point is inside its zone, and failing that its region. The script prints how many points landed at each level.

**Values follow the database.** Fixed choices such as marital status are checked against `21_fixed_choices.csv`, and a value this Gen 1 doesn't offer is left empty. ID types, membership kinds and income sources are found by name, and left out when the lists don't have them.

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

They're listed in `<out>.cases.csv`, next to the SQL file, with each person's local id (see "Ids" below) and what was changed.

## Requirements

- Python 3.10 or later. No packages beyond the standard library.
- A clone of openg2p-data:

  ```bash
  git clone --depth 1 https://github.com/OpenG2P/openg2p-data.git
  ```

- The output folder of [export-gen1-lists](../export-gen1-lists/), run on **the database you'll load into**. The file points at that database's list ids.
- `psql` to load the file.

## Running it

```bash
python3 synthetic_gen1.py --openg2p-data openg2p-data --lists gen1_lists --messy 0.1
```

```bash
psql -X -v ON_ERROR_STOP=1 -f synthetic-gen1.sql "host=<host> dbname=<Gen 1 test database> user=<user>"
```

| Option | What it does |
|---|---|
| `--openg2p-data DIR` | The openg2p-data clone |
| `--lists DIR` | The export-gen1-lists output folder |
| `--copies 5` | The people 5 times over, each copy with other first names and slightly different birth dates (about 500 people per copy) |
| `--region Amhara` | Only kebeles in this region (its name or code) |
| `--messy 0.1` | The share of people given a problem (default 0: none) |
| `--enumerators 6` | How many enumerators to make up |
| `--seed 1` | The same seed makes the same people and records |
| `--out FILE` | Where to write it (default `synthetic-gen1.sql`) |

It prints what it made, table by table.

## Loading

The file is loaded in one transaction. If anything fails, nothing is kept. In order, it:

1. **Checks the code lists.** Every list id the file uses must stand for the same name in this database, for example `g2p_crop` id 4 must be `Malt Barley` in both. If not, the load stops and shows an example. This happens when the lists were exported from another database.
2. **Takes new ids.** The file numbers its rows from 1. The load adds each table's highest id, so they never collide with what's there. The same file can be loaded more than once; each load adds new people.
3. **Inserts the rows.** The company is the database's first one, and the import source is `ODK` when the database has it. A column this database doesn't have is left out, and the load says so.
4. **Moves Odoo's id sequences** past the new rows, so Odoo can go on creating records.

It ends by saying which `res_partner` ids it added.

## Ids

- **Local ids.** A row's id in the file. After loading, a person's `res_partner` id is the local id plus the number the load prints (`local id n is id 961+n`).
- **Unique id and farmer ID.** Gen 1 requires `unique_id` to be unique, so the load makes it from the record's id: `8` and the id in 9 digits, for example `8000000362`. The farmer ID is `FR-` and the unique id.

## Finding and removing them

Every made-up person and household has `res_partner.comment` set to `synthetic: openg2p-data`:

```sql
SELECT id, name, farmer_id FROM res_partner WHERE comment = 'synthetic: openg2p-data';
```

To remove them, delete their records first (memberships, IDs, phones, lands, crops, livestock and the link tables), then the `res_partner` rows. The made-up enumerators have `enumerator_user_id` `enumerator001` and so on.

## What it doesn't make

- **Amharic and other-language names.** openg2p-data has English names only, so `first_name_amh` and the other non-English name fields are empty.
- **Ethiopian-style names.** Names come from openg2p-data as they are: English names, and in a few cases a name that doesn't match the person's gender. The family name is openg2p-data's last name, shared by the household. The grandfather's name is a made-up first name, the same for a household.
- **Photos and documents.** Files in object storage aren't rows, so none are made.
- **History.** No audit log (`g2p_change_log`) or change requests.
- **Free-text land fields.** Land use, soil fertility and how the land was acquired are free text in Gen 1. The values are a few plausible words, not what enumerators actually typed.
- **Land sizes** are openg2p-data's (about 1 to 8 hectares), larger than most Ethiopian holdings.

## Tested

1 Dec 2026, on a copy of the local Gen 1 staging database (`socialregistry_staging`, 24 kebeles), with lists exported from it:

- 500 people, 100 households and 72 people in no household loaded in about a second. 2,500 people (`--copies 5`) loaded on top of two earlier loads of the same file, with no clash of ids or unique ids.
- Most GPS points fell in their woreda's boundary; the rest in their zone or region.
- The migration's own reader (`farmer_profile/source.py`) read every unit made, with its households, IDs, phones, incomes, lands, crops, region-to-kebele names, language, import source and enumerator. Only the units with a `birth_year_typo` failed, one each, as they should.
- A crop renamed in the database stopped the load, and nothing was kept.
