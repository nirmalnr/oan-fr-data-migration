#!/usr/bin/env python3
"""A sample of Gen 1 (farmer profile, Odoo) from PROD, its personal data
replaced, as one SQL file to load into the staging Gen 1.

  SOURCE_DSN="<PROD Gen 1, read-only user>" python3 staging_sample.py --list-columns
  SOURCE_DSN="<PROD Gen 1, read-only user>" python3 staging_sample.py --units 10
  psql -X -v ON_ERROR_STOP=1 -f staging-sample.sql "<staging Gen 1>"

README.md next to this file says what it reads, what it replaces and how.
"""
import argparse
import collections
import datetime
import hashlib
import hmac
import json
import os
import random
import re
import secrets
import sys

import psycopg2

# -- what is copied --------------------------------------------------------------------------

# The sample's own rows, in the order they are inserted: (table, which rows, the ids they are picked by)
SAMPLED = [
    ("g2p_enumerator", "id = ANY(%s)", ("enumerators",)),
    ("res_partner", "id = ANY(%s)", ("partners",)),
    ("g2p_group_membership", '"group" = ANY(%s) AND individual = ANY(%s)', ("households", "partners")),
    ("g2p_reg_id", "partner_id = ANY(%s)", ("partners",)),
    ("g2p_phone_number", "partner_id = ANY(%s)", ("partners",)),
    ("g2p_land_information", "partner_id = ANY(%s)", ("partners",)),
    ("g2p_crop_information", "partner_id = ANY(%s)", ("partners",)),
    ("g2p_livestock_information", "partner_id = ANY(%s)", ("partners",)),
]
# Staging may have these already: added where the id is missing
SHARED = {"g2p_enumerator"}

# Many-to-many tables between the sample's rows and a list (or each other):
# table -> (its column, that column's table, the other column, the other table).
# Those in Odoo's field table (ir_model_fields) are found there too.
LINK_TABLES = {
    "g2p_group_membership_g2p_group_membership_kind_rel": (
        "g2p_group_membership_id", "g2p_group_membership", "g2p_group_membership_kind_id", "g2p_group_membership_kind"),
    "g2p_hh_income_res_partner_rel": ("res_partner_id", "res_partner", "g2p_hh_income_id", "g2p_hh_income"),
    "g2p_crop_information_g2p_illness_type_rel": (
        "g2p_crop_information_id", "g2p_crop_information", "g2p_illness_type_id", "g2p_illness_type"),
}

# Gen 1's code lists: copied in full, added to staging where the id is missing. The lists of
# ../export-gen1-lists, and the import sources.
LISTS = ["g2p_region", "g2p_zone", "g2p_woreda", "g2p_kebele", "g2p_season", "g2p_crop_category", "g2p_crop",
         "g2p_illness_type", "g2p_livestock_type", "g2p_machinery", "g2p_finance_access", "g2p_hh_income",
         "g2p_water_source", "g2p_lang", "g2p_primary_commodity", "g2p_primary_cooperative", "g2p_cooperative_union",
         "gender_type", "g2p_group_membership_kind", "g2p_id_type", "g2p_import_source"]

# Tables records link to that are neither copied nor lists: the links are left empty
NOT_COPIED: set[str] = set()
# Odoo's own tables (users, companies, countries, mail, files, ...): links to them are left empty
ODOO_OWN = ("res_", "ir_", "mail_", "calendar_", "discuss_", "website_", "storage_", "base_", "bus_", "auth_",
            "sms_", "portal_", "account_", "uom_", "product_", "utm_", "hr_", "resource_", "queue_")

# -- what happens to each column -------------------------------------------------------------

# Columns of these Odoo field types are copied without a rule: they can't hold a name or a
# number written by hand. Unless the column's name says it may be personal (PERSONAL).
SAFE_TYPES = {"selection", "boolean", "integer", "float", "monetary", "date", "datetime"}
PERSONAL = re.compile(r"phone|mobile|mail|name|address|street|birth|latitude|longitude|gps|coord|polygon|geo|"
                      r"national|passport|_no$|number$|remark|note|comment|signature|photo|image|token|password|"
                      r"contact|owner|person", re.I)
# A list's own columns that are safe whatever their name
LIST_COLUMNS = {"id", "code", "name", "display_name", "complete_name", "value", "description"}

_ODOO = {"create_uid": "null", "write_uid": "null", "create_date": "keep", "write_date": "keep"}
_keep = lambda *cols: dict.fromkeys(cols, "keep")  # noqa: E731

# The rules written by hand. They come first; a column without one is treated by its Odoo
# field type, or stops the script.
RULES = {
    "res_partner": {
        **_ODOO,
        **_keep("id", "active", "is_registrant", "is_group", "gender", "age_int", "martial_status", "education",
                "is_disabled", "farming_type", "has_personal_phone", "has_national_id", "hh_is_household_head",
                "is_psnp_user", "registration_date", "state", "size_of_family", "number_of_children_in_family",
                "number_of_males_in_family", "number_of_females_in_family", "other_family_member_own_land",
                "other_farmer_in_hh", "father_included", "mother_included", "is_farmer", "occupation", "disabled",
                "primary_Language", "rec_import_source", "enumerator_id", "region", "zone", "woreda", "kebele",
                "type", "lang", "tz", "color", "is_company", "employee", "partner_share", "kind"),
        **dict.fromkeys(("name", "display_name", "complete_name", "given_name", "family_name", "gf_name_eng",
                         "first_name_amh", "family_name_amh", "gf_name_amh", "first_name_other", "family_name_other",
                         "gf_name_other", "company_name", "commercial_company_name"), "name"),
        **dict.fromkeys(("address", "rejection_reason", "disabled_reason", "street", "street2", "city", "zip",
                         "comment", "function", "website", "birth_place"), "text"),
        **dict.fromkeys(("farmer_id", "ref", "barcode", "vat", "company_registry"), "id"),
        **dict.fromkeys(("phone", "mobile", "phone_sanitized"), "phone"),
        **dict.fromkeys(("email", "email_normalized"), "email"),
        **dict.fromkeys(("signup_token", "signup_type", "signup_expiration"), "null"),
        "birthdate": "birthdate", "partner_latitude": "coords", "partner_longitude": "coords",
        "odk_instance_id": "hex", "additional_g2p_info": "json",
    },
    "g2p_group_membership": {**_ODOO, **_keep("id", "group", "individual", "start_date", "ended_date", "status",
                                              "is_ended")},
    "g2p_reg_id": {**_ODOO, **_keep("id", "partner_id", "id_type", "status", "expiry_date"),
                   "value": "id", "description": "text"},
    "g2p_phone_number": {**_ODOO, **_keep("id", "partner_id", "phone_type", "disabled", "date_collected"),
                         "phone_no": "phone", "phone_sanitized": "phone"},
    "g2p_land_information": {**_ODOO, **_keep("id", "partner_id", "ownership_type", "total_land_area",
                                              "certficate_provided", "year_of_acquisition", "current_land_use",
                                              "soil_fertility", "means_of_acquisition", "land_kebele"),
                             "land_id": "id", "polygon_data": "polygon", "remark": "text"},
    "g2p_crop_information": {**_ODOO, **_keep("id", "partner_id", "crop", "season", "collected_gc", "collected_ec",
                                              "is_diseased")},
    "g2p_livestock_information": {**_ODOO, **_keep("id", "partner_id", "livestock_type", "number_of_livestock",
                                                   "season", "collected_gc", "collected_ec", "is_diseased")},
    "g2p_enumerator": {**_ODOO, **_keep("id", "data_collection_date", "enum_altitude", "enum_accuracy"),
                       "name": "name", "enumerator_user_id": "id", "enum_latitude": "coords",
                       "enum_longitude": "coords"},
}

# -- replacing values ---------------------------------------------------------------------------

LOWER, UPPER, DIGITS, HEX = "abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "0123456789", "0123456789abcdef"
ETHIOPIC = [chr(c) for c in range(0x1200, 0x135B) if chr(c).isalpha()]  # syllables, not punctuation or numerals
WORD = re.compile(r"\w+")
DECIMAL = re.compile(r"-?\d+\.\d+")


class Scrubber:
    """Replacements keyed with a secret: the same value always gets the same replacement."""

    def __init__(self, key: bytes):
        self.key = key

    def _rng(self, kind, value):
        return random.Random(hmac.new(self.key, f"{kind}\0{value}".encode(), hashlib.sha256).digest())

    def word(self, kind, word, hex_only=False):
        r, out = self._rng(kind, word), []
        for ch in word:
            if hex_only:
                out.append(r.choice(HEX) if ch.lower() in HEX else ch)
            elif ch in DIGITS:
                out.append(r.choice(DIGITS))
            elif ch in LOWER:
                out.append(r.choice(LOWER))
            elif ch in UPPER:
                out.append(r.choice(UPPER))
            elif "ሀ" <= ch <= "፿":
                out.append(r.choice(ETHIOPIC) if ch.isalpha() else ch)
            elif ch.isalnum():  # any other script: never kept
                out.append(r.choice(LOWER))
            else:
                out.append(ch)
        return "".join(out)

    def words(self, kind, text, hex_only=False):
        def one(m):
            w = m.group()
            if hex_only and not all(c in HEX for c in w.lower()):
                return w  # e.g. the "uuid" of "uuid:8f2a..."
            return self.word(kind, w, hex_only)
        return WORD.sub(one, text)

    def phone(self, text):
        digits = re.sub(r"\D", "", text)
        if len(digits) <= 8:
            return self.word("phone", text)
        new, skip, out = iter(self.word("phone", digits[-8:])), len(digits) - 8, []
        for ch in text:
            if ch.isdigit() and skip:
                skip -= 1
                out.append(ch)  # the prefix: kept
            elif ch.isdigit():
                out.append(next(new))
            else:
                out.append(ch)
        return "".join(out)

    def birthdate(self, text):
        m = re.fullmatch(r"(-?\d+)-(\d\d)-(\d\d)(.*)", text)
        if not m:
            return self.word("birthdate", text)
        r = self._rng("birthdate", text)
        return f"{m.group(1)}-{r.randint(1, 12):02d}-{r.randint(1, 28):02d}{m.group(4)}"

    def _offset(self, kind, value):
        r = self._rng(kind, value)
        return r.choice((-1, 1)) * r.uniform(0.02, 0.08)  # degrees: about 2 to 8 km

    @staticmethod
    def _move(number, by):
        decimals = len(number.split(".")[1]) if "." in number else 0
        return f"{float(number) + by:.{max(decimals, 4)}f}"

    def coords(self, text):
        try:
            if float(text) == 0:
                return text
        except ValueError:
            return self.word("coords", text)
        return self._move(text, self._offset("coords", text))

    def polygon(self, text):
        by = self._offset("polygon", text)
        return DECIMAL.sub(lambda m: self._move(m.group(), by), text)

    def json(self, text):
        try:
            data = json.loads(text)
        except ValueError:
            return self.words("text", text)

        def walk(v):
            if isinstance(v, str):
                return self.words("text", v)
            if isinstance(v, list):
                return [walk(x) for x in v]
            if isinstance(v, dict):
                return {k: walk(x) for k, x in v.items()}
            return v
        return json.dumps(walk(data), ensure_ascii=False)

    def apply(self, rule, value):
        if value is None or rule in ("keep", "ref"):
            return value
        if rule == "null":
            return None
        if rule in ("name", "text", "email", "id"):
            return self.words(rule, value)
        if rule == "hex":
            return self.words("hex", value, hex_only=True)
        return getattr(self, rule)(value)


# -- units: as the migration makes them (farmer_profile/source.py) ----------------------------------

IN_SCOPE = "p.is_registrant AND NOT p.is_group AND p.active"


def select_farmers(cur, complete=False):
    extra = """ AND EXISTS (SELECT 1 FROM g2p_group_membership m WHERE m.individual = p.id)
                AND EXISTS (SELECT 1 FROM g2p_land_information l WHERE l.partner_id = p.id)
                AND EXISTS (SELECT 1 FROM g2p_crop_information c WHERE c.partner_id = p.id)""" if complete else ""
    cur.execute("SELECT p.id FROM res_partner p WHERE " + IN_SCOPE + extra + " ORDER BY p.id")
    return [r[0] for r in cur.fetchall()]


Unit = collections.namedtuple("Unit", "key farmers households")


def units(cur, farmer_ids):
    """The units these farmers belong to, each whole: a household with all its active
    members (households that share a member are one unit), or a farmer in none."""
    cur.execute("SELECT id FROM res_partner WHERE id = ANY(%s) AND active AND NOT is_group", (farmer_ids,))
    people = {r[0] for r in cur.fetchall()}
    cur.execute("""
        SELECT m."group", m.individual FROM g2p_group_membership m JOIN res_partner p ON p.id = m.individual
         WHERE NOT coalesce(m.is_ended, false) AND p.active AND NOT p.is_group AND m."group" IS NOT NULL
         ORDER BY 1, 2""")
    parent, members, groups_of = {}, collections.defaultdict(list), collections.defaultdict(list)

    def root(g):
        while parent[g] != g:
            parent[g] = parent[parent[g]]
            g = parent[g]
        return g

    for group, person in cur.fetchall():
        parent.setdefault(group, group)
        members[group].append(person)
        groups_of[person].append(group)
    for groups in groups_of.values():
        for other in groups[1:]:
            a, b = root(groups[0]), root(other)
            parent[max(a, b)] = min(a, b)
    together = collections.defaultdict(list)
    for group in parent:
        together[root(group)].append(group)
    out, done = [], set()
    for fid in farmer_ids:
        if fid not in people:
            continue
        if fid not in groups_of:
            out.append(Unit(f"solo-{fid}", (fid,), ()))
            continue
        top = root(groups_of[fid][0])
        if top not in done:
            done.add(top)
            households = tuple(sorted(together[top]))
            out.append(Unit(f"household-{top}", tuple(sorted({p for g in households for p in members[g]})), households))
    return out


def choose_units(cur, n, ids, complete, seed):
    chosen = units(cur, sorted(int(i) for i in ids)) if ids else []
    if n:
        have = {u.key for u in chosen}
        rest = [u for u in units(cur, select_farmers(cur, complete)) if u.key not in have]
        chosen += random.Random(seed).sample(rest, min(n, len(rest)))
    return chosen


# -- what PROD has ----------------------------------------------------------------------------------

def exists(cur, table):
    cur.execute("SELECT to_regclass(%s)", (table,))
    return cur.fetchone()[0] is not None


def columns(cur, table):
    """[(name, type, not null)], and {column: the table it links to}, from its foreign keys."""
    cur.execute("""SELECT a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull FROM pg_attribute a
                    WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum""",
                (table,))
    cols = cur.fetchall()
    cur.execute("""SELECT a.attname, c.confrelid::regclass::text FROM pg_constraint c
                     JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
                    WHERE c.contype = 'f' AND c.conrelid = %s::regclass AND cardinality(c.conkey) = 1""", (table,))
    return cols, dict(cur.fetchall())


def odoo_fields(cur, tables):
    """{table: {column: field}}: Odoo's own description of its stored fields (ir_model_fields)."""
    if not exists(cur, "ir_model_fields"):
        return {}
    cur.execute("""SELECT replace(f.model, '.', '_'), f.name, f.ttype, replace(f.relation, '.', '_'),
                          to_jsonb(f)->>'relation_table', to_jsonb(f)->>'column1', to_jsonb(f)->>'column2'
                     FROM ir_model_fields f
                    WHERE replace(f.model, '.', '_') = ANY(%s) AND coalesce(f.store, true)""", (tables,))
    out = collections.defaultdict(dict)
    for table, name, ttype, relation, rel_table, col1, col2 in cur.fetchall():
        out[table][name] = {"ttype": ttype, "relation": relation, "relation_table": rel_table,
                            "column1": col1, "column2": col2}
    return out


def odoo_own(table):
    return table.startswith(ODOO_OWN)


class Plan:
    """What is copied, and what happens to every column. Reads PROD's structure only, no values."""

    def __init__(self, cur, null_unknown=False):
        self.sampled = [s for s in SAMPLED if exists(cur, s[0])]
        names = [s[0] for s in self.sampled]
        self.lists = [t for t in LISTS if exists(cur, t)]
        self.missing = [t for t in [s[0] for s in SAMPLED] + LISTS if t not in names + self.lists]
        self.fields = odoo_fields(cur, names + self.lists)
        self.unknown_targets = collections.defaultdict(set)  # a table not known -> who links to it
        self.not_copied = collections.defaultdict(set)       # a table not copied -> who links to it

        # many-to-many tables: the known ones, and those Odoo's field table names
        found = dict(LINK_TABLES)
        for t in names:
            for f in self.fields.get(t, {}).values():
                if f["ttype"] == "many2many" and f["relation_table"] and f["column1"] and f["column2"]:
                    found.setdefault(f["relation_table"], (f["column1"], t, f["column2"], f["relation"]))
        self.link_tables = {}
        for lt, (c1, t1, c2, t2) in found.items():
            if t1 not in names or not exists(cur, lt):
                continue
            if t2 in names or t2 in self.lists:
                self.link_tables[lt] = (c1, t1, c2, t2)
            elif odoo_own(t2) or t2 in NOT_COPIED or null_unknown:
                self.not_copied[t2].add(lt)
            else:
                self.unknown_targets[t2].add(lt)

        self.meta, self.rules, self.why, self.unknown = {}, {}, {}, collections.defaultdict(list)
        for t in names + self.lists:
            cols, fks = columns(cur, t)
            links = {**{n: f["relation"] for n, f in self.fields.get(t, {}).items()
                        if f["ttype"] == "many2one" and f["relation"]}, **fks}
            self.meta[t] = (cols, links)
            for name, _, _ in cols:
                rule, why = self._treat(t, name, links.get(name), t in self.lists, names)
                if rule is None and why.startswith("link to"):
                    target = links[name]
                    if null_unknown:
                        rule, why = "null", f"link to {target}: not copied"
                        self.not_copied[target].add(f"{t}.{name}")
                    else:
                        self.unknown_targets[target].add(f"{t}.{name}")
                elif rule == "null" and why.startswith("link to") and links[name] not in names:
                    self.not_copied[links[name]].add(f"{t}.{name}")
                if rule is None and not why.startswith("link to"):  # those are told as tables, above
                    if null_unknown:
                        rule, why = "null", "no rule: left empty (--null-unknown)"
                    else:
                        self.unknown[t].append(name)
                self.rules[(t, name)], self.why[(t, name)] = rule, why
        for lt, (c1, _, c2, _) in self.link_tables.items():
            cols, _ = columns(cur, lt)
            self.meta[lt] = (cols, {})
            for name, _, _ in cols:
                self.rules[(lt, name)] = "keep" if name in (c1, c2) else "null"
                self.why[(lt, name)] = "link" if name in (c1, c2) else "not a link column"

    def _treat(self, t, col, target, is_list, sampled):
        """(rule, why); rule None: it needs one written."""
        rule = RULES.get(t, {}).get(col)
        if rule:
            return rule, "rule"
        if target:
            if target in sampled:
                return ("null", f"link to {target}: lists don't link to records") if is_list else ("ref", f"link to {target}")
            if target in self.lists:
                return "keep", f"link to {target}"
            if odoo_own(target) or target in NOT_COPIED or is_list:
                return "null", f"link to {target}: not copied"
            return None, f"link to {target}: not a known list"
        if col in _ODOO:
            return _ODOO[col], "rule"
        ttype = self.fields.get(t, {}).get(col, {}).get("ttype")
        if is_list:
            if col in LIST_COLUMNS or not PERSONAL.search(col):
                return "keep", "a list's column"
            return None, "a list's column whose name says it may be personal"
        if ttype in SAFE_TYPES:
            if PERSONAL.search(col):
                return None, f"{ttype} field whose name says it may be personal"
            return "keep", f"{ttype} field"
        return None, f"{ttype} field" if ttype else "no Odoo field"

    def tables(self):
        return [s[0] for s in self.sampled] + self.lists + list(self.link_tables)

    def lists_in_order(self):
        """Lists, each after those it links to."""
        out, seen = [], set()

        def visit(t, path=()):
            if t in seen or t in path:
                return
            for col, target in self.meta[t][1].items():
                if target in self.lists and target != t and self.rules[(t, col)] == "keep":
                    visit(target, path + (t,))
            seen.add(t)
            out.append(t)
        for t in self.lists:
            visit(t)
        return out


def read_rows(cur, table, cols, where=None, params=()):
    """Every value as text, so that what the driver can't read (a year 20023) is copied as it is."""
    q = "SELECT " + ", ".join(f"{ident(c)}::text" for c, _, _ in cols) + f" FROM {ident(table)}"
    cur.execute(q + (f" WHERE {where}" if where else ""), params)
    return cur.fetchall()


# -- writing SQL ----------------------------------------------------------------------------------

def ident(name):
    return '"' + name.replace('"', '""') + '"'


def text(value):
    return "'" + str(value).replace("'", "''") + "'"


# Run in staging. A column PROD has and staging hasn't is left out, and said so; a column
# staging has and PROD hasn't gets staging's default.
FUNCTIONS = r"""
CREATE FUNCTION pg_temp.sample_load(tbl text, cols text[], data jsonb, only_new boolean) RETURNS void
LANGUAGE plpgsql AS $f$
DECLARE have text[]; lost text[]; list text;
BEGIN
  SELECT array_agg(a.attname::text ORDER BY a.attnum) INTO have FROM pg_attribute a
   WHERE a.attrelid = tbl::regclass AND a.attnum > 0 AND NOT a.attisdropped AND a.attname = ANY(cols);
  SELECT array_agg(c) INTO lost FROM unnest(cols) c
   WHERE NOT c = ANY(have) AND EXISTS (SELECT 1 FROM jsonb_array_elements(data) e WHERE e->>c IS NOT NULL);
  IF lost IS NOT NULL THEN
    IF current_setting('sample.strict', true) = 'on' THEN
      RAISE EXCEPTION '%: staging has no column %, which holds data in PROD', tbl, lost;
    END IF;
    RAISE NOTICE '%: staging has no column %: its data is left out', tbl, lost;
  END IF;
  SELECT string_agg(format('%I', c), ', ') INTO list FROM unnest(have) c;
  EXECUTE format('INSERT INTO %I (%s) SELECT %s FROM jsonb_populate_recordset(NULL::%I, $1)', tbl, list, list, tbl)
       || CASE WHEN only_new THEN ' ON CONFLICT (id) DO NOTHING' ELSE '' END USING data;
END $f$;

-- A list's id that staging has already must be the same value: its code where both have one, else its name
CREATE FUNCTION pg_temp.sample_check(tbl text, data jsonb) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE n int; example text;
BEGIN
  EXECUTE format($q$
    SELECT count(*), min(format('id %%s: %%s in PROD, %%s in staging', e->>'id', p.v, s.v))
      FROM jsonb_array_elements($1) e JOIN %I t ON t.id = (e->>'id')::int,
           LATERAL (SELECT CASE WHEN e->>'code' IS NOT NULL AND to_jsonb(t)->>'code' IS NOT NULL THEN e->>'code'
                           ELSE coalesce(e->'name'->>'en_US', e->>'name') END AS v) p,
           LATERAL (SELECT CASE WHEN e->>'code' IS NOT NULL AND to_jsonb(t)->>'code' IS NOT NULL THEN to_jsonb(t)->>'code'
                           ELSE coalesce(to_jsonb(t)->'name'->>'en_US', to_jsonb(t)->>'name') END AS v) s
     WHERE p.v IS DISTINCT FROM s.v$q$, tbl) INTO n, example USING data;
  IF n > 0 THEN
    RAISE EXCEPTION '%: % ids stand for another value in staging than in PROD (e.g. %)', tbl, n, example;
  END IF;
END $f$;

CREATE FUNCTION pg_temp.sample_set(tbl text, col text, row_id bigint, val text) RETURNS void LANGUAGE plpgsql AS $f$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = tbl::regclass AND attname = col AND NOT attisdropped) THEN
    EXECUTE format('UPDATE %I SET %I = %L WHERE id = %s', tbl, col, val, row_id);
  END IF;
END $f$;
"""


class Writer:
    def __init__(self):
        self.parts = []

    def _quote(self, data):
        while True:
            tag = "d" + secrets.token_hex(4)
            if f"${tag}$" not in data:
                return f"${tag}${data}${tag}$"

    def call(self, function, *args):
        """A function call, inside DO, so that psql prints nothing for it."""
        body = f"PERFORM pg_temp.{function}({', '.join(args)});"
        self.parts.append(f"DO {self._quote(f'BEGIN {body} END')};")

    def rows(self, table, names, rows, only_new=False, check=False):
        cols = "ARRAY[" + ", ".join(text(n) for n in names) + "]::text[]"
        for i in range(0, len(rows), 1000):
            data = json.dumps([dict(zip(names, r)) for r in rows[i:i + 1000]], ensure_ascii=False,
                              separators=(",", ":"), default=str)
            self.call("sample_load", text(table), cols, self._quote(data) + "::jsonb", "true" if only_new else "false")
            if check:
                self.call("sample_check", text(table), self._quote(data) + "::jsonb")

    def comment(self, line):
        self.parts.append(f"\n-- {line}")


def value_for_json(typ, value):
    if value is not None and typ in ("json", "jsonb"):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--units", type=int, default=0, help="how many random units to take")
    ap.add_argument("--ids", nargs="+", default=[], help="also the units of these farmers (Odoo ids)")
    ap.add_argument("--complete", action="store_true",
                    help="random units only among farmers with a household, a land and a crop")
    ap.add_argument("--seed", type=int, help="the same seed picks the same units again")
    ap.add_argument("--out", default="staging-sample.sql")
    ap.add_argument("--source", default=os.environ.get("SOURCE_DSN"), help="PROD Gen 1, libpq form (default SOURCE_DSN)")
    ap.add_argument("--null-unknown", action="store_true",
                    help="leave columns without a rule, and links to tables not known, empty instead of stopping")
    ap.add_argument("--strict-columns", action="store_true",
                    help="the load stops when staging lacks a column that holds data, instead of leaving it out")
    ap.add_argument("--list-columns", action="store_true", help="show what happens to every column, and stop")
    ap.add_argument("--statement-timeout", default="5min", help="each query on PROD is stopped after this")
    args = ap.parse_args(argv)
    if not args.source:
        ap.error("set SOURCE_DSN or --source")
    if not (args.units or args.ids or args.list_columns):
        ap.error("give --units N and/or --ids")

    conn = psycopg2.connect(args.source)
    conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
    cur = conn.cursor()
    cur.execute("SET statement_timeout = %s", (args.statement_timeout,))
    cur.execute("SET lock_timeout = '1s'")
    plan = Plan(cur, args.null_unknown)

    if args.list_columns:
        for t in plan.tables():
            kind = ("list: copied in full" if t in plan.lists else "many-to-many" if t in plan.link_tables
                    else "the sample's rows")
            print(f"{t}  ({kind})")
            for name, typ, _ in plan.meta[t][0]:
                rule = plan.rules[(t, name)] or "?? needs a rule"
                print(f"  {name:36} {typ[:26]:26} {rule:10} {plan.why[(t, name)]}")
        for target, users in sorted(plan.not_copied.items()):
            print(f"not copied, links left empty: {target}  (from {', '.join(sorted(users))})")
        for target, users in sorted(plan.unknown_targets.items()):
            print(f"?? not a known list: {target}  (from {', '.join(sorted(users))})")
        for t in plan.missing:
            print(f"not in this database: {t}")
        return 1 if plan.unknown or plan.unknown_targets else 0

    if plan.unknown or plan.unknown_targets:
        print("Nothing was written. Every column needs a rule, and every table records link to must be known:",
              file=sys.stderr)
        for t, names in plan.unknown.items():
            for name in names:
                typ = next(ty for n, ty, _ in plan.meta[t][0] if n == name)
                cur.execute(f"SELECT count({ident(name)}) FROM {ident(t)}")
                print(f"  column {t}.{name} ({typ}, {plan.why[(t, name)]}): holds data in {cur.fetchone()[0]} rows."
                      " Give it a rule in RULES", file=sys.stderr)
        for target, users in sorted(plan.unknown_targets.items()):
            print(f"  table {target}, linked from {', '.join(sorted(users))}: add it to LISTS (copied in full) "
                  "or NOT_COPIED (links left empty)", file=sys.stderr)
        print("Or pass --null-unknown to leave them all empty.", file=sys.stderr)
        return 1

    chosen = choose_units(cur, args.units, args.ids, args.complete, args.seed)
    if not chosen:
        print("no units found", file=sys.stderr)
        return 1
    households = sorted({h for u in chosen for h in u.households})
    partners = {f for u in chosen for f in u.farmers} | set(households)
    # Everyone who was ever in these households, archived or gone, is part of their story
    cur.execute('SELECT individual FROM g2p_group_membership WHERE "group" = ANY(%s)', (households,))
    partners |= {r[0] for r in cur.fetchall() if r[0] is not None}
    enumerators = []
    if plan.rules.get(("res_partner", "enumerator_id")) in ("keep", "ref"):
        cur.execute("SELECT DISTINCT enumerator_id FROM res_partner WHERE id = ANY(%s) AND enumerator_id IS NOT NULL",
                    (sorted(partners),))
        enumerators = sorted(r[0] for r in cur.fetchall())
    ids = {"partners": sorted(partners), "households": households, "enumerators": enumerators}

    scrub = Scrubber(os.environ.get("SAMPLE_KEY", "").encode() or secrets.token_bytes(32))
    out, counts, dropped, later, kept = Writer(), {}, collections.Counter(), [], {}

    for t in plan.lists_in_order():
        cols = plan.meta[t][0]
        names = [c for c, _, _ in cols]
        rows = [[value_for_json(ty, scrub.apply(plan.rules[(t, n)], v)) for (n, ty, _), v in zip(cols, row)]
                for row in read_rows(cur, t, cols)]
        counts[t] = len(rows)
        out.comment(f"{t}: {len(rows)} rows, added where staging hasn't the id, checked where it has")
        out.rows(t, names, rows, only_new=True, check=True)

    for t, where, by in plan.sampled:
        cols, links = plan.meta[t]
        names = [c for c, _, _ in cols]
        notnull = {c for c, _, nn in cols if nn}
        params = tuple(sorted(kept.get(b, ids.get(b, []))) for b in by)
        rows, mine = [], []
        for row in read_rows(cur, t, cols, where, params):
            values, ok, deferred = [], True, []
            for (name, typ, _), value in zip(cols, row):
                rule = plan.rules[(t, name)]
                if rule == "ref" and value is not None:
                    target = links[name]
                    if target == t:
                        deferred.append((name, value))  # its own table: set once all rows are in
                        value = None
                    elif target in kept and int(value) not in kept[target]:
                        ok = ok and name not in notnull
                        value = None  # outside the sample
                if rule == "null" and value is not None and name in notnull:
                    raise SystemExit(f"{t}.{name} can't be left empty (NOT NULL): give it a rule in RULES")
                values.append(value_for_json(typ, scrub.apply(rule, value)))
            if not ok:
                dropped[t] += 1
                continue
            rows.append(values)
            if "id" in names:
                rid = int(values[names.index("id")])
                mine.append(rid)
                later += [(t, name, value, rid) for name, value in deferred]
        if "id" in names:
            kept[t] = set(mine)
        if t == "res_partner":
            kept["partners"] = kept[t]
        counts[t] = len(rows)
        out.comment(f"{t}: {len(rows)} rows" + (", added where staging hasn't the id" if t in SHARED else ""))
        out.rows(t, names, rows, only_new=t in SHARED)

    for lt, (c1, t1, c2, t2) in plan.link_tables.items():
        cols = plan.meta[lt][0]
        names = [c for c, _, _ in cols]
        where, params = f"{ident(c1)} = ANY(%s)", [sorted(kept.get(t1, []))]
        if t2 in kept:
            where += f" AND {ident(c2)} = ANY(%s)"
            params.append(sorted(kept[t2]))
        rows = [[scrub.apply(plan.rules[(lt, n)], v) for n, v in zip(names, row)]
                for row in read_rows(cur, lt, cols, where, tuple(params))]
        counts[lt] = len(rows)
        out.comment(f"{lt}: {len(rows)} rows")
        out.rows(lt, names, rows)

    if later:
        out.comment("links of records to others of the same table")
    for t, name, value, rid in later:
        if int(value) in kept.get(t, ()):
            out.call("sample_set", text(t), text(name), str(rid), text(value))

    with_id = [t for t in plan.tables() if "id" in [c for c, _, _ in plan.meta[t][0]]]
    out.comment("Odoo's id sequences: past the rows added")
    out.parts.append(f"""DO $$ DECLARE t text; s text; BEGIN
  FOREACH t IN ARRAY ARRAY[{', '.join(text(t) for t in with_id)}] LOOP
    s := CASE WHEN to_regclass(t) IS NOT NULL THEN pg_get_serial_sequence(t, 'id') END;
    IF s IS NOT NULL THEN
      EXECUTE format('SELECT setval(%L, GREATEST((SELECT coalesce(max(id), 1) FROM %I), (SELECT last_value FROM %s)))', s, t, s);
    END IF;
  END LOOP;
END $$;""")
    conn.rollback()
    conn.close()

    nulled = sorted(f"{t}.{n}" for (t, n), why in plan.why.items() if "--null-unknown" in why)
    farmers = sum(len(u.farmers) for u in chosen)
    head = ["-- A sample of Gen 1 PROD for staging, personal data replaced (helper-scripts/staging-sample)",
            f"-- Made {datetime.datetime.now(datetime.timezone.utc):%Y-%m-%d %H:%M} UTC: {len(chosen)} units, "
            f"{farmers} farmers, {len(households)} households",
            "-- Load: psql -X -v ON_ERROR_STOP=1 -f <this file> \"<staging Gen 1>\"   (one transaction)"]
    if nulled:
        head.append("-- Left empty, no rule: " + ", ".join(nulled))
    with open(args.out, "w", encoding="utf-8") as f:
        f.write("\n".join(head) + "\n\\set ON_ERROR_STOP on\nBEGIN;\n"
                + ("SET LOCAL sample.strict = 'on';\n" if args.strict_columns else "")
                + FUNCTIONS + "\n".join(out.parts) + "\nCOMMIT;\n")

    print(f"{args.out}: {len(chosen)} units ({sum(1 for u in chosen if u.households)} households, "
          f"{sum(1 for u in chosen if not u.households)} farmers in none), {farmers} farmers", file=sys.stderr)
    for t in plan.tables():
        note = f"  ({dropped[t]} left out: they point outside the sample)" if dropped[t] else ""
        print(f"  {t:52} {counts.get(t, 0):>7} rows{note}", file=sys.stderr)
    for t in plan.missing:
        print(f"  {t:52} not in PROD", file=sys.stderr)
    for target, users in sorted(plan.not_copied.items()):
        print(f"  links left empty, to {target}: {', '.join(sorted(users))}", file=sys.stderr)
    if nulled:
        print("  left empty, no rule: " + ", ".join(nulled), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
