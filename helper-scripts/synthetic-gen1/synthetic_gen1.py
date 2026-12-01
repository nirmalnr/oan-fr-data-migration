#!/usr/bin/env python3
"""Made-up Gen 1 (farmer profile, Odoo) farmers, as one SQL file to load into a Gen 1
test database. The people come from openg2p-data; the code list ids from export-gen1-lists.

  python3 synthetic_gen1.py --openg2p-data <openg2p-data clone> --lists <export-gen1-lists folder>
  psql -X -v ON_ERROR_STOP=1 -f synthetic-gen1.sql "<Gen 1 test database>"

README.md next to this file says what it makes and how.
"""
import argparse
import collections
import csv
import datetime
import json
import math
import random
import re
import secrets
import sys
from pathlib import Path

# Written on every made-up farmer and household (res_partner.comment), to find them again
MARK = "synthetic: openg2p-data"

# -- reading the inputs ---------------------------------------------------------------------------


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as f:
        return [{k: (v if v != "" else None) for k, v in row.items()} for row in csv.DictReader(f)]


class Lists:
    """Gen 1's code lists, as export-gen1-lists wrote them (one CSV per list, with Odoo ids)."""

    FILES = {"regions": "01_regions.csv", "zones": "02_zones.csv", "woredas": "03_woredas.csv",
             "kebeles": "04_kebeles.csv", "seasons": "05_seasons.csv", "crops": "07_crops.csv",
             "illnesses": "08_illness_types.csv", "livestock": "09_livestock_types.csv",
             "incomes": "12_household_income.csv", "languages": "14_languages.csv", "genders": "18_genders.csv",
             "kinds": "19_membership_kinds.csv", "id_types": "20_id_types.csv", "choices": "21_fixed_choices.csv"}
    TABLES = {"regions": "g2p_region", "zones": "g2p_zone", "woredas": "g2p_woreda", "kebeles": "g2p_kebele",
              "seasons": "g2p_season", "crops": "g2p_crop", "illnesses": "g2p_illness_type",
              "livestock": "g2p_livestock_type", "incomes": "g2p_hh_income", "languages": "g2p_lang",
              "kinds": "g2p_group_membership_kind", "id_types": "g2p_id_type"}

    def __init__(self, folder):
        folder = Path(folder)
        self.rows = {}
        for key, name in self.FILES.items():
            self.rows[key] = read_csv(folder / name) if (folder / name).exists() else []
        self.import_sources = []  # not exported; looked up by name at load time
        self.used = collections.defaultdict(set)  # list -> ids the file points at, checked at load
        choices = collections.defaultdict(set)
        for c in self.rows["choices"]:
            choices[(c["model"], c["field"])].add(c["value"])
        self.choices = choices

    def by_name(self, key, name):
        name = name.lower()
        for r in self.rows[key]:
            if (r.get("name") or "").lower() == name:
                return r
        return None

    def use(self, key, row):
        if row is None:
            return None
        self.used[key].add(int(row["id"]))
        return int(row["id"])

    def choice(self, model, field, value):
        """value when it is one of the field's options in this Gen 1 (or the options are unknown), else None."""
        opts = self.choices.get((model, field))
        return value if not opts or value in opts else None


class Places:
    """Where farmers live: a kebele with its woreda, zone and region, and a point inside it."""

    def __init__(self, lists: Lists, boundaries: Path | None, only_region: str | None, rng):
        self.lists, self.rng = lists, rng
        def one(key):  # code -> row, for the codes only one row has
            count = collections.Counter(r["code"] for r in lists.rows[key])
            return {r["code"]: r for r in lists.rows[key] if r["code"] and count[r["code"]] == 1}
        regions, zones, woredas = one("regions"), one("zones"), one("woredas")
        chains = []
        for k in lists.rows["kebeles"]:
            w = woredas.get(k["woreda_code"])
            z = zones.get(w["zone_code"]) if w else None
            r = regions.get(z["region_code"]) if z else None
            if r:
                chains.append((r, z, w, k))
        if not chains:  # no kebele with a whole chain: woredas only
            for w in woredas.values():
                z = zones.get(w["zone_code"])
                r = regions.get(z["region_code"]) if z else None
                if r:
                    chains.append((r, z, w, None))
        if only_region:
            chains = [c for c in chains if only_region.lower() in (c[0]["code"].lower(), c[0]["name"].lower())]
        if not chains:
            raise SystemExit("no kebele or woreda in the lists has a whole region-zone-woreda chain"
                             + (f" in region {only_region}" if only_region else ""))
        self.chains = chains
        self.shapes = self._shapes(boundaries) if boundaries else {}
        self.found = collections.Counter()

    @staticmethod
    def _shapes(folder):
        out = {}
        for level in ("region", "zone", "woreda"):
            path = folder / f"{level}.geojson"
            if not path.exists():
                continue
            names = collections.Counter()
            features = json.loads(path.read_text())["features"]
            for f in features:
                names[f["properties"].get("area_name", "").lower()] += 1
            for f in features:
                g = f["geometry"]
                polys = [g["coordinates"]] if g["type"] == "Polygon" else g["coordinates"]
                out[(level, "pcode", f["properties"]["pcode"])] = polys
                name = f["properties"].get("area_name", "").lower()
                if names[name] == 1:
                    out[(level, "name", name)] = polys
        return out

    def _shape(self, region, zone, woreda):
        for level, row in (("woreda", woreda), ("zone", zone), ("region", region)):
            for code in (row.get("pcode"), row["code"], "ET" + row["code"]):
                if code and (level, "pcode", code) in self.shapes:
                    return level, self.shapes[(level, "pcode", code)]
            if level == "woreda" and (level, "name", row["name"].lower()) in self.shapes:
                return level, self.shapes[(level, "name", row["name"].lower())]
        return None, None

    def pick(self):
        r, z, w, k = self.rng.choice(self.chains)
        level, polys = self._shape(r, z, w)
        self.found[level or "none"] += 1
        point = self._point(polys) if polys else None
        return {"region": self.lists.use("regions", r), "zone": self.lists.use("zones", z),
                "woreda": self.lists.use("woredas", w), "kebele": self.lists.use("kebeles", k) if k else None,
                "point": point, "names": (r["name"], z["name"], w["name"], k["name"] if k else None)}

    def _point(self, polys):
        xs = [p[0] for poly in polys for p in poly[0]]
        ys = [p[1] for poly in polys for p in poly[0]]
        for _ in range(200):
            x, y = self.rng.uniform(min(xs), max(xs)), self.rng.uniform(min(ys), max(ys))
            if any(inside(x, y, poly[0]) and not any(inside(x, y, hole) for hole in poly[1:]) for poly in polys):
                return round(y, 6), round(x, 6)  # lat, lon
        return None


def inside(x, y, ring):
    hit, j = False, len(ring) - 1
    for i in range(len(ring)):
        (xi, yi), (xj, yj) = ring[i][:2], ring[j][:2]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            hit = not hit
        j = i
    return hit


def near(rng, point, metres):
    """A point within about `metres` of this one."""
    lat, lon = point
    d = rng.uniform(0, metres) / 111_000
    a = rng.uniform(0, 2 * math.pi)
    return round(lat + d * math.sin(a), 6), round(lon + d * math.cos(a) / max(math.cos(math.radians(lat)), 0.1), 6)


def plot(rng, centre, hectares):
    """A four-cornered field of about this size, as Gen 1 stores it: [[lat, lng], ...]."""
    side = math.sqrt(max(hectares, 0.01) * 10_000) / 111_000
    lat, lon = centre
    k = 1 / max(math.cos(math.radians(lat)), 0.1)
    corners = [(-1, -1), (1, -1), (1, 1), (-1, 1)]
    return str([[round(lat + dy * side / 2 * rng.uniform(0.8, 1.2), 6),
                 round(lon + dx * side / 2 * k * rng.uniform(0.8, 1.2), 6)] for dx, dy in corners])


def ethiopian(d: datetime.date) -> str:
    """The Ethiopian calendar date, as Gen 1's collected_ec holds it: d/m/yyyy."""
    jdn = d.toordinal() + 1721425
    r = (jdn - 1723856) % 1461
    n = r % 365 + 365 * (r // 1460)
    year = 4 * ((jdn - 1723856) // 1461) + r // 365 - r // 1460
    return f"{n % 30 + 1}/{n // 30 + 1}/{year}"


# -- the people --------------------------------------------------------------------------------------

MARITAL = {"MARRIED": "married", "SINGLE": "single", "WIDOWED": "widowed", "DIVORCED": "divorced"}
EDUCATION = {"ILLITERATE": "illiterate", "CAN_READ_AND_WRITE": "read_write", "BASIC": "basic",
             "INTERMEDIARY": "intermediary", "HIGHER_EDUCATION": "higher_education"}
INCOME = {"AGRICULTURE": "crop production", "LIVESTOCK": "livestock production",
          "GOVT_EMPLOYMENT": "government/ ngo support"}
LIVESTOCK_BANDS = {"BAND_1_5": (1, 5), "BAND_6_10": (6, 10), "BAND_11_20": (11, 20), "BAND_21_PLUS": (21, 60)}
LANGUAGE_WEIGHTS = {"amharic": 30, "afaan oromoo": 35, "tigrinya": 8, "sidamo": 5, "somali": 7, "wolaytta": 4}
REJECTIONS = ["Duplicate registration", "Photo is not clear", "Land information is incomplete",
              "National ID does not match the name"]
LAND_USE = ["Crop production", "Crop production", "Grazing", "Mixed", "Fallow"]
FERTILITY = ["High", "Medium", "Medium", "Low"]
ACQUISITION = ["Inheritance", "Inheritance", "Land redistribution", "Rent", "Gift"]

# Problems the migration has to handle, put in on purpose with --messy (see README)
CASES = ["duplicate_person", "shared_uid", "bad_phone", "birth_year_typo", "no_gender", "age_mismatch",
         "no_kebele", "zero_land_area"]


def people(folder: Path):
    """openg2p-data's people and households. household-info/ holds the same people with their land
    and livestock; demography/ without."""
    for sub in ("household-info", "demography"):
        if (folder / sub / "individuals.csv").exists():
            return read_csv(folder / sub / "individuals.csv"), read_csv(folder / sub / "households.csv")
    raise SystemExit(f"{folder}: no household-info/individuals.csv or demography/individuals.csv. "
                     "Give the folder of an openg2p-data clone")


def age_on(birth: datetime.date, day: datetime.date):
    return day.year - birth.year - ((day.month, day.day) < (birth.month, birth.day))


class Ids:
    """Each table's rows numbered from 1. The load adds what the database already uses."""

    def __init__(self):
        self.n = collections.Counter()

    def next(self, table):
        self.n[table] += 1
        return self.n[table]


class Generator:
    def __init__(self, args, lists: Lists, places: Places, rng: random.Random):
        self.args, self.lists, self.places, self.rng = args, lists, places, rng
        self.ids = Ids()
        self.rows = collections.defaultdict(list)
        self.cases = []
        self.uids = []        # (farmer row, uid) given so far: shared_uid reuses one
        self.persons = []     # farmer rows: duplicate_person copies one
        self.units_made = []  # each unit's people, household, creation time and state: for History
        self.enumerators = [self._enumerator() for _ in range(args.enumerators)]

    # -- small helpers
    def digits(self, n):
        return "".join(self.rng.choice("0123456789") for _ in range(n))

    def weighted(self, pairs):
        values, weights = zip(*pairs)
        return self.rng.choices(values, weights)[0]

    def yes(self, p):
        return "yes" if self.rng.random() < p else "no"

    def sel(self, model, field, value):
        return self.lists.choice(model, field, value)

    def _enumerator(self):
        i = self.ids.next("g2p_enumerator")
        place = self.places.pick()
        point = near(self.rng, place["point"], 3000) if place["point"] else (None, None)
        row = {"id": i, "name": f"{self.rng.choice(self.first_names)} {self.rng.choice(self.first_names)}",
               "enumerator_user_id": f"enumerator{i:03d}", "data_collection_date": None,
               "enum_latitude": point[0], "enum_longitude": point[1],
               "enum_altitude": round(self.rng.uniform(1500, 2800), 1), "enum_accuracy": round(self.rng.uniform(3, 15), 1)}
        self.rows["g2p_enumerator"].append(row)
        return row

    first_names: list[str] = []  # openg2p-data's first names, set in main()
    male_names: list[str] = []

    # -- one unit: a household with its members, or a farmer in none
    def unit(self, members, household, head_id):
        rng = self.rng
        place = self.places.pick()
        home = near(rng, place["point"], 1500) if place["point"] else None
        state = self.weighted([("approved", 80), ("draft", 12), ("update_requested", 5), ("rejected", 3)])
        registered = datetime.date(2024, 1, 1) + datetime.timedelta(days=rng.randint(0, 900))
        enumerator = rng.choice(self.enumerators)
        enumerator["data_collection_date"] = max(enumerator["data_collection_date"] or registered, registered)
        language = self._language()
        created = datetime.datetime.combine(registered, datetime.time(rng.randint(6, 17), rng.randint(0, 59)))
        family_ids = {}

        head = next((m for m in members if m["internal_record_id"] == head_id), members[0])
        grandfather = self.rng.choice(self.male_names)
        for m in members:
            pid = self.ids.next("res_partner")
            family_ids[m["internal_record_id"]] = pid
            self._person(pid, m, place, home, state, registered, created, enumerator, language,
                         grandfather if m["last_name"] == head["last_name"] else rng.choice(self.male_names),
                         is_head=m is head and household is not None, household=household, members=members)

        made = {"people": list(family_ids.values()), "household": None, "created": created, "state": state,
                "enumerator": enumerator["id"]}
        self.units_made.append(made)
        if household is None:
            return
        gid = self.ids.next("res_partner")
        made["household"] = gid
        self.rows["res_partner"].append({
            **self._partner_base(gid, created), "is_group": True,
            "name": f"{head['last_name'].upper()} HOUSEHOLD", "state": state, "registration_date": registered,
            "region": place["region"], "zone": place["zone"], "woreda": place["woreda"], "kebele": place["kebele"],
            "enumerator_id": enumerator["id"], "rec_import_source": None,
        })
        for m in members:
            mid = self.ids.next("g2p_group_membership")
            self.rows["g2p_group_membership"].append({
                "id": mid, "group": gid, "individual": family_ids[m["internal_record_id"]],
                "status": self.sel("g2p.group.membership", "status", "active"), "is_ended": False,
                "start_date": created, "create_date": created, "write_date": created})
            kind = self._kind(m, head)
            if kind:
                self.rows["g2p_group_membership_g2p_group_membership_kind_rel"].append(
                    {"g2p_group_membership_id": mid, "g2p_group_membership_kind_id": kind})

    def _kind(self, m, head):
        if m is head:
            name = "Head"
        elif (m["marital_status"] == "MARRIED" and head["marital_status"] == "MARRIED"
              and m["gender"] != head["gender"] and abs(int(m["estimated_age"]) - int(head["estimated_age"])) < 20):
            name = "Wife - Head" if m["gender"] == "FEMALE" else "Husband - Head"
        elif int(head["estimated_age"]) - int(m["estimated_age"]) >= 15:
            name = "Son" if m["gender"] == "MALE" else "Daughter"
        else:
            name = "Other"
        return self.lists.use("kinds", self.lists.by_name("kinds", name))

    def _language(self):
        known = [(r, LANGUAGE_WEIGHTS.get((r["name"] or "").lower(), 1)) for r in self.lists.rows["languages"]]
        return self.lists.use("languages", self.weighted(known)) if known else None

    def _partner_base(self, pid, created):
        return {"id": pid, "company_id": "@company", "commercial_partner_id": pid, "type": "contact",
                "lang": "en_US", "active": True, "is_registrant": True, "is_company": False,
                "create_date": created, "write_date": created, "comment": MARK}

    def _person(self, pid, m, place, home, state, registered, created, enumerator, language, grandfather,
                is_head, household, members):
        rng, lists = self.rng, self.lists
        case = rng.choice(CASES) if rng.random() < self.args.messy else None
        if case == "duplicate_person" and not self.persons:
            case = None
        if case == "shared_uid" and not self.uids:
            case = None
        birth = datetime.date.fromisoformat(m["birth_date"])
        lands = [x for x in json.loads(m.get("land") or "[]") if x.get("land_access") == "TRUE" and x.get("land_size")]
        animals = json.loads(m.get("livestock") or "[]")
        disabled = bool(json.loads(m.get("disabilities") or "[]"))
        adult = age_on(birth, registered) >= 18
        livelihood = m.get("primary_livelihood")
        is_farmer = bool(lands or animals) or livelihood in ("AGRICULTURE", "LIVESTOCK")
        farming = ("mixed_farming" if lands and animals else "crop_farming" if lands
                   else "livestock_farming" if animals else None)
        phone = self._phone() if adult and json.loads(m.get("phone_numbers") or "[]") else None
        unique = pid if is_farmer else None  # the load makes it from the record's id: unique in Gen 1
        given, family = m["first_name"], m["last_name"]
        model = "res.partner"
        row = {
            **self._partner_base(pid, created), "is_group": False,
            "given_name": given, "family_name": family, "gf_name_eng": grandfather,
            "name": f"{given} {family} {grandfather}".upper(),
            "gender": (m["gender"] or "").lower() or None, "birthdate": birth, "age_int": age_on(birth, registered),
            "martial_status": self.sel(model, "martial_status", MARITAL.get(m["marital_status"])),
            "education": self.sel(model, "education", EDUCATION.get(m["education_level"] or "")),
            "is_disabled": "yes" if disabled else "no", "is_farmer": "yes" if is_farmer else "no",
            "farming_type": self.sel(model, "farming_type", farming),
            "has_personal_phone": "yes" if phone else "no", "phone": phone,
            "hh_is_household_head": "yes" if is_head else "no",
            "state": state, "rejection_reason": rng.choice(REJECTIONS) if state == "rejected" else None,
            "registration_date": registered, "region": place["region"], "zone": place["zone"],
            "woreda": place["woreda"], "kebele": place["kebele"],
            "partner_latitude": home[0] if home else None, "partner_longitude": home[1] if home else None,
            "address": ", ".join(x for x in place["names"][::-1] if x),
            "primary_Language": language, "enumerator_id": enumerator["id"],
            "unique_id": unique, "farmer_id": unique,
            "odk_instance_id": f"uuid:{self._uuid()}", "is_psnp_user": rng.random() < 0.15,
            "rec_import_source": "@odk",
        }
        if is_head:
            kids = sum(1 for x in members if int(x["estimated_age"]) < 18)
            row.update({"size_of_family": len(members), "number_of_children_in_family": kids,
                        "number_of_males_in_family": sum(x["gender"] == "MALE" for x in members),
                        "number_of_females_in_family": sum(x["gender"] == "FEMALE" for x in members),
                        "other_farmer_in_hh": self.yes(0.3), "other_family_member_own_land": self.yes(0.2),
                        "father_included": rng.random() < 0.1, "mother_included": rng.random() < 0.15})
        gender = lists.rows["genders"]
        if gender and row["gender"] not in {g["value"] for g in gender}:
            row["gender"] = None

        uid = self.digits(12) if adult and rng.random() < 0.85 else None
        if case == "duplicate_person":
            twin_row, twin_uid = rng.choice(self.persons)
            for k in ("given_name", "family_name", "gf_name_eng", "name", "gender", "birthdate", "age_int"):
                row[k] = twin_row[k]
            uid = twin_uid or self.digits(12)
            self._case(case, row, f"same person as {twin_row['name']} (local id {twin_row['id']})")
        elif case == "shared_uid":
            other, uid = rng.choice(self.uids)  # its 12 digits
            self._case(case, row, f"UID also on {other['name']} (local id {other['id']})")
        elif case == "bad_phone":
            row["phone"] = rng.choice(["09-11", "0911 22", "+25191122334455", "n/a"])
            row["has_personal_phone"] = "yes"
            self._case(case, row, f"phone {row['phone']}")
        elif case == "birth_year_typo":
            row["birthdate"] = f"{birth.year}{rng.randint(0, 9)}-{birth.month:02d}-{birth.day:02d}"
            self._case(case, row, f"birth date {row['birthdate']}")
        elif case == "no_gender":
            row["gender"] = None
            self._case(case, row, "no gender")
        elif case == "age_mismatch":
            row["age_int"] = row["age_int"] + rng.choice([-11, 9, 13])
            self._case(case, row, f"age {row['age_int']}, birth date {birth}")
        elif case == "no_kebele":
            row["kebele"] = None
            self._case(case, row, "woreda without kebele")

        row["has_national_id"] = "yes" if uid else "no"
        self.rows["res_partner"].append(row)
        self.persons.append((row, uid))
        for name, value in (("UID", f"{uid[:4]} {uid[4:8]} {uid[8:]}" if uid else None),
                            ("FAN", self.digits(16) if uid and rng.random() < 0.3 else None),
                            ("Farmer ODK ACK ID", self._ack() if is_farmer else None)):
            t = lists.by_name("id_types", name)
            if value and t:
                self.rows["g2p_reg_id"].append({"id": self.ids.next("g2p_reg_id"), "partner_id": pid,
                                                "id_type": lists.use("id_types", t), "value": value,
                                                "status": self.sel("g2p.reg.id", "status", "valid"),
                                                "create_date": created, "write_date": created})
        if uid and case != "shared_uid":
            self.uids.append((row, uid))
        if row["phone"]:
            self.rows["g2p_phone_number"].append({"id": self.ids.next("g2p_phone_number"), "partner_id": pid,
                                                  "phone_no": row["phone"], "phone_type": "primary",
                                                  "date_collected": registered, "create_date": created,
                                                  "write_date": created})
        income = lists.by_name("incomes", INCOME.get(livelihood or "", "others"))
        if (is_head or household is None) and income:
            self.rows["g2p_hh_income_res_partner_rel"].append({"res_partner_id": pid,
                                                               "g2p_hh_income_id": lists.use("incomes", income)})

        for land in lands:
            area = round(float(land["land_size"]), 2)
            if case == "zero_land_area":
                area, case = 0, None
                self._case("zero_land_area", row, "a land of 0 ha")
            spot = near(rng, home, 800) if home else None
            self.rows["g2p_land_information"].append({
                "id": self.ids.next("g2p_land_information"), "partner_id": pid,
                "land_id": f"LND-{self.digits(3)}-{self.digits(5)}",
                "ownership_type": self.sel("g2p.land.information", "ownership_type",
                                           self.weighted([("owner", 70), ("tenant", 12), ("crop_share", 10),
                                                          ("family_gift", 8)])),
                "total_land_area": area, "certficate_provided": rng.random() < 0.6,
                "year_of_acquisition": datetime.date(rng.randint(1985, registered.year), 1, 1),
                "current_land_use": rng.choice(LAND_USE), "soil_fertility": rng.choice(FERTILITY),
                "means_of_acquisition": rng.choice(ACQUISITION), "land_kebele": row["kebele"],
                "polygon_data": plot(rng, spot, area) if spot else None,
                "remark": None, "create_date": created, "write_date": created})
        if lands:
            for _ in range(rng.randint(1, 3)):
                self._crop(pid, registered, created)
        for a in animals:
            self._livestock(pid, a, registered, created)

    def _case(self, case, row, detail):
        self.cases.append({"case": case, "local_id": row["id"], "name": row["name"], "detail": detail})

    def _phone(self):
        return "+2519" + self.digits(8)

    def _ack(self):
        return "".join(self.rng.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(3)) + "-" + "-".join(
            self.digits(n) for n in (4, 4, 4, 4, 6))

    def _uuid(self):
        return "".join(self.rng.choice("0123456789abcdef") for _ in range(32))

    def _season(self):
        s = self.lists.rows["seasons"]
        return self.lists.use("seasons", self.rng.choice(s)) if s else None

    def _crop(self, pid, registered, created):
        crops = self.lists.rows["crops"]
        if not crops:
            return
        cid = self.ids.next("g2p_crop_information")
        diseased = self.rng.random() < 0.12
        self.rows["g2p_crop_information"].append({
            "id": cid, "partner_id": pid, "crop": self.lists.use("crops", self.rng.choice(crops)),
            "season": self._season(), "collected_gc": registered, "collected_ec": ethiopian(registered),
            "is_diseased": "yes" if diseased else "no", "create_date": created, "write_date": created})
        ills = [r for r in self.lists.rows["illnesses"] if (r.get("illness_type") or "crop") == "crop"]
        if diseased and ills:
            for ill in self.rng.sample(ills, min(len(ills), self.rng.randint(1, 2))):
                self.rows["g2p_crop_information_g2p_illness_type_rel"].append(
                    {"g2p_crop_information_id": cid, "g2p_illness_type_id": self.lists.use("illnesses", ill)})

    def _livestock(self, pid, animal, registered, created):
        species = (animal.get("livestock_species") or "").lower().rstrip("s")
        t = next((r for r in self.lists.rows["livestock"] if (r["name"] or "").lower().rstrip("s") == species), None)
        if not t:
            return
        low, high = LIVESTOCK_BANDS.get(animal.get("livestock_counts"), (1, 10))
        self.rows["g2p_livestock_information"].append({
            "id": self.ids.next("g2p_livestock_information"), "partner_id": pid,
            "livestock_type": self.lists.use("livestock", t), "number_of_livestock": self.rng.randint(low, high),
            "season": self._season(), "collected_gc": registered, "collected_ec": ethiopian(registered),
            "is_diseased": self.yes(0.08), "create_date": created, "write_date": created})

    def run(self, individuals, households, copies):
        by_household = collections.defaultdict(list)
        for p in individuals:
            by_household[p["household_id"]].append(p)
        heads = {h["internal_record_id"]: h["head_individual_id"] for h in households}
        units = [(by_household[h], h, heads.get(h)) for h in sorted(k for k in by_household if k)]
        units += [([p], None, None) for p in by_household.get(None, [])]
        names = collections.defaultdict(list)
        for p in individuals:
            names[p["gender"]].append(p["first_name"])
        for copy in range(copies):
            for members, household, head in units:
                if copy:  # the same households again, with other first names
                    members = [{**m, "first_name": self.rng.choice(names[m["gender"]]),
                                "birth_date": str(datetime.date.fromisoformat(m["birth_date"])
                                                  + datetime.timedelta(days=self.rng.randint(-200, 200)))}
                               for m in members]
                self.unit(members, household, head)


# -- history: Gen 1's change log and update requests ------------------------------------------------

# Gen 1 started logging changes here; nothing before it is in the log (as with a real log that
# was switched on after the first registrations)
LOG_START = datetime.datetime(2024, 7, 1)
LOG_END = datetime.datetime(2026, 11, 28, 17, 0)

STR, INT, FLOAT, BOOL, DATE, M2O, M2M = "str", "int", "float", "bool", "date", "m2o", "m2m"
# The fields Gen 1 logs for each record, as the history migration reads them
# (farmer_profile/gen1_log.py): field -> (kind, the list its ids are in)
LOGGED = {
    "res_partner": ("res.partner", {
        **{f: (STR, None) for f in ("name", "given_name", "family_name", "gf_name_eng", "gender", "martial_status",
                                    "education", "is_disabled", "farming_type", "has_personal_phone",
                                    "has_national_id", "hh_is_household_head", "is_farmer", "state",
                                    "rejection_reason", "odk_instance_id", "other_family_member_own_land",
                                    "other_farmer_in_hh", "address")},
        **{f: (INT, None) for f in ("age_int", "size_of_family", "number_of_children_in_family",
                                    "number_of_males_in_family", "number_of_females_in_family")},
        "partner_latitude": (FLOAT, None), "partner_longitude": (FLOAT, None),
        "is_psnp_user": (BOOL, None), "father_included": (BOOL, None), "mother_included": (BOOL, None),
        "birthdate": (DATE, None), "registration_date": (DATE, None),
        "region": (M2O, "regions"), "zone": (M2O, "zones"), "woreda": (M2O, "woredas"), "kebele": (M2O, "kebeles"),
        "primary_Language": (M2O, "languages"), "hh_income_type": (M2M, "incomes")}),
    "g2p_phone_number": ("g2p.phone.number", {"phone_no": (STR, None), "phone_type": (STR, None)}),
    "g2p_reg_id": ("g2p.reg.id", {"id_type": (M2O, "id_types"), "value": (STR, None), "status": (STR, None)}),
    "g2p_land_information": ("g2p.land.information", {
        **{f: (STR, None) for f in ("land_id", "ownership_type", "polygon_data", "current_land_use",
                                    "soil_fertility", "means_of_acquisition")},
        "total_land_area": (FLOAT, None), "certficate_provided": (BOOL, None), "year_of_acquisition": (DATE, None),
        "land_kebele": (M2O, "kebeles")}),
    "g2p_crop_information": ("g2p.crop.information", {
        "crop": (M2O, "crops"), "season": (M2O, "seasons"), "collected_gc": (DATE, None),
        "collected_ec": (STR, None), "is_diseased": (STR, None), "illness_type": (M2M, "illnesses")}),
    "g2p_livestock_information": ("g2p.livestock.information", {
        "livestock_type": (M2O, "livestock"), "number_of_livestock": (INT, None), "season": (M2O, "seasons"),
        "collected_gc": (DATE, None), "collected_ec": (STR, None), "is_diseased": (STR, None)}),
    "g2p_group_membership": ("g2p.group.membership", {"kind": (M2M, "kinds")}),
}
CHILDREN = ("g2p_reg_id", "g2p_phone_number", "g2p_land_information", "g2p_crop_information",
            "g2p_livestock_information")
EDUCATION_ORDER = ["illiterate", "read_write", "basic", "intermediary", "higher_education"]
UPDATE_MESSAGES = ["Corrected at the kebele office", "Farmer asked for a correction", "Data quality review",
                   "Updated during the annual verification"]


def pg_quoted(s, specials):
    """s as Postgres writes it inside a record or an array: in double quotes when it has to be."""
    if s == "" or any(c in specials or c.isspace() for c in s):
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"' if specials == ARRAY_SPECIALS else '""') + '"'
    return s


RECORD_SPECIALS, ARRAY_SPECIALS = ',()"\\', ',{}"\\'


def logged(kind, value, names=None, as_text=False):
    """A value as Gen 1's log holds it: Odoo's read() value, written by psycopg2 into a text column.
    A many2one is "(12,Amhara)", a many2many "{3,4}" (in *_text: "{"(3,Head)",...}"), empty "false"."""
    names = names or {}
    if kind == M2M:
        value = value or []
        if as_text:
            return "{" + ",".join(pg_quoted(f"({i},{pg_quoted(names.get(i, ''), RECORD_SPECIALS)})", ARRAY_SPECIALS)
                                  for i in value) + "}"
        return "{" + ",".join(str(i) for i in value) + "}"
    if value is None or value is False:
        return "false"
    if kind == M2O:
        return f"({value},{pg_quoted(names.get(value, ''), RECORD_SPECIALS)})"
    if kind == BOOL:
        return "true" if value else "false"
    if isinstance(value, datetime.datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, datetime.date):
        return value.isoformat()
    return str(value)


class History:
    """The made-up records' history in Gen 1: a change log (audit database) and update requests.

    Each unit's story: registered (the record as first imported), maybe edited while draft,
    approved or rejected, then for approved farmers 1 to 3 later changes (each an update request
    approved by a validator, or a staff edit of a land, crop, phone or ID), and for those in
    update_requested a pending request. It is written backwards from the records as they are,
    so the log always ends at what the farmer database holds."""

    def __init__(self, gen: Generator, rng: random.Random, messy: float):
        self.gen, self.rng, self.lists, self.messy = gen, rng, gen.lists, messy
        self.logs, self.lines, self.requests, self.cases = [], [], [], []
        self.request_no = self.session_no = 0
        self.sessions = {}
        self.names = {key: {int(r["id"]): r.get("name") or "" for r in rows}
                      for key, rows in self.lists.rows.items() if rows and "id" in rows[0]}
        self.kebeles_of = collections.defaultdict(list)
        for _, _, w, k in gen.places.chains:
            if k:
                self.kebeles_of[int(w["id"])].append(int(k["id"]))
        rows = gen.rows
        # the records as they are now, which the history ends at; changed backwards as it goes
        self.now = {(t, r["id"]): dict(r) for t in LOGGED for r in rows.get(t, [])}
        for r in rows["g2p_hh_income_res_partner_rel"]:
            self.now[("res_partner", r["res_partner_id"])].setdefault("hh_income_type", []).append(r["g2p_hh_income_id"])
        for r in rows["g2p_group_membership_g2p_group_membership_kind_rel"]:
            self.now[("g2p_group_membership", r["g2p_group_membership_id"])].setdefault("kind", []).append(
                r["g2p_group_membership_kind_id"])
        for r in rows["g2p_crop_information_g2p_illness_type_rel"]:
            self.now[("g2p_crop_information", r["g2p_crop_information_id"])].setdefault("illness_type", []).append(
                r["g2p_illness_type_id"])
        self.children = collections.defaultdict(list)  # partner -> its records
        for t in CHILDREN:
            for r in rows.get(t, []):
                self.children[r["partner_id"]].append((t, r["id"]))
        self.memberships = collections.defaultdict(list)  # household -> its memberships
        for r in rows["g2p_group_membership"]:
            self.memberships[r["group"]].append(("g2p_group_membership", r["id"]))
        self.last_change = {}  # record -> when it last changed: its write_date

    # -- small helpers
    def between(self, a, b):
        if b <= a:
            return a
        return a + datetime.timedelta(seconds=self.rng.randint(0, int((b - a).total_seconds())))

    def request(self):
        self.request_no += 1
        return self.request_no

    def session(self, user, at):
        key = (user, at.date())
        if key not in self.sessions:
            self.session_no += 1
            self.sessions[key] = self.session_no
        return self.sessions[key]

    def display(self, table, rec):
        if table == "res_partner":
            return rec.get("name") or ""
        if table == "g2p_phone_number":
            return rec.get("phone_no") or ""
        if table == "g2p_land_information":
            return rec.get("land_id") or ""
        if table == "g2p_crop_information":
            return self.names.get("crops", {}).get(rec.get("crop"), "")
        if table == "g2p_reg_id":
            return rec.get("value") or ""
        return f"{LOGGED[table][0]},{rec['id']}"

    def log(self, table, rid, method, user, at, request, changes, log_type="full"):
        """One log: changes = [(field, old, new)] in the record's own values."""
        model, fields = LOGGED[table]
        entry = {"local": len(self.logs), "model": model, "table": table, "res_id": rid, "method": method,
                 "log_type": log_type, "user": user, "at": at, "request": request,
                 "session": self.session(user, at), "name": self.display(table, self.now[(table, rid)])}
        self.logs.append(entry)
        for field, old, new in changes:
            kind, key = fields[field]
            names = self.names.get(key, {}) if key else {}
            fast = log_type == "fast" and method == "write"
            self.lines.append({"log": entry, "model": model, "field": field, "user": user, "at": at,
                               "old_value": "false" if fast else logged(kind, old, names),
                               "new_value": logged(kind, new, names),
                               "old_value_text": "false" if fast else logged(kind, old, names, as_text=True),
                               "new_value_text": logged(kind, new, names, as_text=True)})
        if method != "unlink":
            self.last_change[(table, rid)] = max(self.last_change.get((table, rid), at), at)

    def created(self, table, rid, user, at, request):
        rec = self.now[(table, rid)]
        fields = LOGGED[table][1]
        changes = [(f, None, rec.get(f)) for f in fields if rec.get(f) not in (None, [], "")
                   and not (isinstance(rec.get(f), str) and rec[f].startswith("@"))]
        self.log(table, rid, "create", user, at, request, changes)

    # -- changes, made backwards: the old value is made up, the new one is the record now
    def partner_change(self, pid):
        """(field, old, new) changes to a farmer, the record set back to the old values; None if none fits."""
        rng, rec = self.rng, self.now[("res_partner", pid)]
        options = []
        if rec.get("given_name") and len(rec["given_name"]) > 3:
            options.append("given_name")
        if rec.get("martial_status"):
            options.append("martial_status")
        if rec.get("education") in EDUCATION_ORDER[1:]:
            options.append("education")
        if rec.get("woreda") and len(self.kebeles_of.get(rec["woreda"], [])) > 1:
            options.append("kebele")
        if rec.get("has_personal_phone") == "yes":
            options.append("has_personal_phone")
        if isinstance(rec.get("birthdate"), datetime.date):
            options.append("birthdate")
        if rec.get("primary_Language") and len(self.names.get("languages", {})) > 1:
            options.append("primary_Language")
        if (rec.get("size_of_family") or 0) > 1:
            options.append("size_of_family")
        if not options:
            return None
        field = rng.choice(options)
        new = rec.get(field)
        if field == "given_name":
            i = rng.randrange(1, len(new) - 1)
            old = new[:i] + new[i + 1:] if rng.random() < 0.5 else new[:i] + new[i] + new[i:]
            changes = [(field, old, new)]
            old_name = f"{old} {rec.get('family_name') or ''} {rec.get('gf_name_eng') or ''}".upper().strip()
            changes.append(("name", old_name, rec["name"]))
            rec["name"] = old_name
        else:
            if field == "martial_status":
                old = rng.choice([o for o in ("single", "married", "divorced", "widowed") if o != new])
            elif field == "education":
                old = EDUCATION_ORDER[EDUCATION_ORDER.index(new) - 1]
            elif field == "kebele":
                old = rng.choice([k for k in self.kebeles_of[rec["woreda"]] if k != new])
            elif field == "has_personal_phone":
                old = "no"
            elif field == "birthdate":
                old = datetime.date(new.year, rng.randint(1, 12), rng.randint(1, 28))
                if old == new:
                    old = old.replace(day=old.day % 28 + 1)
            elif field == "primary_Language":
                old = rng.choice([i for i in self.names["languages"] if i != new])
            else:  # size_of_family
                old = new - 1
            changes = [(field, old, new)]
        rec[field] = old
        return changes

    def child_change(self, pid):
        """(table, id, [(field, old, new)]) for one of the farmer's records; None if none fits."""
        rng = self.rng
        options = []
        for table, rid in self.children.get(pid, []):
            rec = self.now[(table, rid)]
            if table == "g2p_phone_number":
                options.append((table, rid, "phone_no"))
            elif table == "g2p_land_information":
                if (rec.get("total_land_area") or 0) > 0:
                    options.append((table, rid, "total_land_area"))
                options.append((table, rid, "ownership_type"))
            elif table == "g2p_crop_information" and len(self.names.get("seasons", {})) > 1 and rec.get("season"):
                options.append((table, rid, "season"))
            elif table == "g2p_reg_id" and rec.get("value") and re.fullmatch(r"\d{4} \d{4} \d{4}", rec["value"]):
                options.append((table, rid, "value"))
        if not options:
            return None
        table, rid, field = rng.choice(options)
        rec = self.now[(table, rid)]
        new = rec[field]
        if field == "phone_no":
            old = "+2519" + "".join(rng.choice("0123456789") for _ in range(8))
        elif field == "total_land_area":
            old = round(float(new) * rng.uniform(0.5, 1.5), 2)
        elif field == "ownership_type":
            old = rng.choice([o for o in ("owner", "tenant", "crop_share", "family_gift") if o != new])
        elif field == "season":
            old = rng.choice([i for i in self.names["seasons"] if i != new])
        else:  # a UID with one digit wrong
            i = rng.choice([j for j, c in enumerate(new) if c.isdigit()])
            old = new[:i] + str((int(new[i]) + rng.randint(1, 9)) % 10) + new[i + 1:]
        rec[field] = old
        return table, rid, [(field, old, new)]

    def change_request(self, pid, state, at, user, changes, unit, validated=None):
        new_values = {}
        for field, _, new in changes:
            if field != "name":
                new_values[field] = new.isoformat() if isinstance(new, datetime.date) else new
        rid = self.gen.ids.next("res_partner_change_request")
        portal = user == "agent"
        self.requests.append({
            "id": rid, "partner_id": pid, "name": None, "state": state,
            "request_source": "portal" if portal else "odoo", "requested_by": user,
            "validator": "validator" if validated else None, "new_values": new_values,
            "update_message": self.rng.choice(UPDATE_MESSAGES), "replace_related_records": portal,
            "validated_on": validated, "import_source_id": "@odk" if portal else None,
            "enumerator_id": unit["enumerator"] if portal else None, "create_date": at, "write_date": validated or at})

    # -- one unit's story
    def unit(self, u):
        rng = self.rng
        t0 = u["created"]
        people = u["people"]
        farmers = [p for p in people if self.now[("res_partner", p)].get("is_farmer") == "yes"] or people
        state = u["state"]
        approved_at = t0 + datetime.timedelta(days=rng.randint(1, 45), hours=rng.randint(0, 5)) \
            if state != "draft" else None
        events = []  # (when, what)
        if rng.random() < 0.25:
            events.append((self.between(t0 + datetime.timedelta(hours=2),
                                        approved_at or t0 + datetime.timedelta(days=60)), "draft_edit"))
        if approved_at:
            events.append((approved_at, "decided"))
        if state in ("approved", "update_requested"):
            start = max(approved_at, LOG_START) + datetime.timedelta(days=1)
            end = LOG_END - datetime.timedelta(days=10)
            for _ in range(self.gen.rng.choices([0, 1, 2, 3], [40, 30, 20, 10])[0]):
                events.append((self.between(start, end), "version"))
            if rng.random() < 0.05:
                events.append((self.between(start, end), "rejected_request"))
            if rng.random() < 0.05 and any(t == "g2p_phone_number" for p in farmers for t, _ in self.children[p]):
                events.append((self.between(start, end), "phone_removed"))
        if state == "update_requested":
            last = max([at for at, _ in events] + [approved_at])
            events.append((self.between(last + datetime.timedelta(hours=1), LOG_END), "update_requested"))
        added_later = set()
        phantoms = []
        for at, what in sorted(events, reverse=True):  # newest first
            if at < LOG_START:
                continue  # before the log: nothing is known of it
            request = self.request()
            if what == "version":
                pid = rng.choice(farmers)
                kind = "fast" if self.messy and rng.random() < self.messy else "full"
                written = len(self.logs)
                crops = [rid for t, rid in self.children[pid] if t == "g2p_crop_information" and rid not in added_later]
                if crops and rng.random() < 0.2:  # a crop added in this change
                    rid = rng.choice(crops)
                    added_later.add(rid)
                    self.created("g2p_crop_information", rid, "staff", at, request)
                elif rng.random() < 0.6:
                    changes = self.partner_change(pid)
                    if changes:
                        via = rng.choice(["agent", "agent", "staff"])
                        self.change_request(pid, "approved", at - datetime.timedelta(days=rng.randint(1, 14)),
                                            via, changes, u, validated=at)
                        self.log("res_partner", pid, "write", "validator", at, request, changes, kind)
                else:
                    found = self.child_change(pid)
                    if found:
                        table, rid, changes = found
                        self.log(table, rid, "write", "staff", at, request, changes, kind)
                if kind == "fast" and any(lg["method"] == "write" for lg in self.logs[written:]):
                    self.cases.append({"case": "fast_log", "local_id": pid,
                                       "name": self.now[("res_partner", pid)].get("name"),
                                       "detail": f"a change on {at:%Y-%m-%d} logged without its old values"})
            elif what == "draft_edit":
                pid = rng.choice(people)
                changes = self.partner_change(pid)
                if changes:
                    self.log("res_partner", pid, "write", "staff", at, request, changes)
            elif what == "decided":
                for pid in people:
                    rec = self.now[("res_partner", pid)]
                    changes = [("state", "draft", rec["state"] if rec["state"] == "rejected" else "approved")]
                    if rec["state"] == "rejected":
                        changes.append(("rejection_reason", None, rec.get("rejection_reason")))
                        rec["rejection_reason"] = None
                    self.log("res_partner", pid, "write", "validator", at, request, changes)
                    rec["state"] = "draft"
            elif what == "update_requested":
                for pid in people:
                    rec = self.now[("res_partner", pid)]
                    self.log("res_partner", pid, "write", "agent", at, request,
                             [("state", "approved", "update_requested")])
                    rec["state"] = "approved"
                pid = rng.choice(farmers)
                proposal = self.partner_change(pid)
                if proposal:  # pending: not applied, so the record keeps its value
                    for field, old, new in proposal:
                        self.now[("res_partner", pid)][field] = new
                    self.change_request(pid, "pending", at, "agent", [(f, n, o) for f, o, n in proposal], u)
            elif what == "rejected_request":
                pid = rng.choice(farmers)
                proposal = self.partner_change(pid)
                if proposal:
                    for field, old, new in proposal:
                        self.now[("res_partner", pid)][field] = new
                    self.change_request(pid, "rejected", at - datetime.timedelta(days=2), "agent",
                                        [(f, n, o) for f, o, n in proposal], u, validated=at)
            elif what == "phone_removed":
                pid = rng.choice([p for p in farmers if any(t == "g2p_phone_number" for t, _ in self.children[p])])
                rid = self.gen.ids.next("g2p_phone_number")  # a second number, deleted: only in the log
                self.now[("g2p_phone_number", rid)] = {"id": rid, "partner_id": pid, "phone_type": "secondary",
                                                       "phone_no": "+2519" + "".join(rng.choice("0123456789")
                                                                                     for _ in range(8))}
                phantoms.append(("g2p_phone_number", rid, pid))
                self.log("g2p_phone_number", rid, "unlink", "staff", at, request, [])
        if t0 < LOG_START:
            return
        # registered: each record as first imported, in one request
        request = self.request()
        extra = collections.defaultdict(list)
        for table, rid, pid in phantoms:
            extra[pid].append((table, rid))
        for pid in people:
            self.created("res_partner", pid, "importer", t0, request)
            for table, rid in self.children[pid] + extra[pid]:
                if rid not in added_later or table != "g2p_crop_information":
                    self.created(table, rid, "importer", t0, request)
        if u["household"]:
            self.created("res_partner", u["household"], "importer", t0, request)
            for table, rid in self.memberships[u["household"]]:
                self.created(table, rid, "importer", t0, request)

    def run(self):
        for u in self.gen.units_made:
            self.unit(u)
        # log ids in time order, as Gen 1 gives them
        order = sorted(self.logs, key=lambda lg: (lg["at"], lg["request"], lg["local"]))
        for i, lg in enumerate(order, start=1):
            lg["id"] = i
        self.logs = [{k: v for k, v in lg.items() if k != "local"} for lg in order]
        self.lines.sort(key=lambda ln: (ln["log"]["id"], ln["field"]))
        for i, ln in enumerate(self.lines, start=1):
            ln["id"], ln["log_id"] = i, ln.pop("log")["id"]
        # every record's write_date: its last change
        for t in LOGGED:
            for r in self.gen.rows.get(t, []):
                if (t, r["id"]) in self.last_change and "write_date" in r:
                    r["write_date"] = max(r["write_date"], self.last_change[(t, r["id"])])
        self.gen.rows["res_partner_change_request"] = self.requests
        self.gen.cases += self.cases


# -- writing SQL --------------------------------------------------------------------------------------

# The tables written, in order, and which columns hold another row's local id
TABLES = {
    "g2p_enumerator": {"id": "g2p_enumerator"},
    "res_partner": {"id": "res_partner", "commercial_partner_id": "res_partner", "enumerator_id": "g2p_enumerator",
                    "company_id": "@company", "rec_import_source": "@odk", "unique_id": "@unique",
                    "farmer_id": "@farmer"},
    "g2p_group_membership": {"id": "g2p_group_membership", "group": "res_partner", "individual": "res_partner"},
    "g2p_group_membership_g2p_group_membership_kind_rel": {"g2p_group_membership_id": "g2p_group_membership"},
    "g2p_reg_id": {"id": "g2p_reg_id", "partner_id": "res_partner"},
    "g2p_phone_number": {"id": "g2p_phone_number", "partner_id": "res_partner"},
    "g2p_hh_income_res_partner_rel": {"res_partner_id": "res_partner"},
    "g2p_land_information": {"id": "g2p_land_information", "partner_id": "res_partner"},
    "g2p_crop_information": {"id": "g2p_crop_information", "partner_id": "res_partner"},
    "g2p_crop_information_g2p_illness_type_rel": {"g2p_crop_information_id": "g2p_crop_information"},
    "g2p_livestock_information": {"id": "g2p_livestock_information", "partner_id": "res_partner"},
    # Gen 1's update requests (g2p_lock_unlock): left out where that module isn't installed
    "res_partner_change_request": {"id": "res_partner_change_request", "partner_id": "res_partner",
                                   "requested_by": "@user", "validator": "@user", "import_source_id": "@odk",
                                   "enumerator_id": "g2p_enumerator"},
}

FUNCTIONS = r"""
-- Each table's ids start after the highest it has now (kept after COMMIT: the change log needs them)
CREATE TEMP TABLE synth_base (tbl text PRIMARY KEY, base bigint);
-- Gen 1 users the history is by: the first internal users (validator, staff), a portal user (agent),
-- and the superuser for imports
CREATE TEMP TABLE synth_users (role text PRIMARY KEY, id bigint);
INSERT INTO synth_users
  WITH staff AS (SELECT id, row_number() OVER (ORDER BY id) AS n FROM res_users
                  WHERE active AND NOT coalesce(share, false) AND id > 2)
  SELECT 'validator', coalesce((SELECT id FROM staff WHERE n = 1), 2)
  UNION ALL SELECT 'staff', coalesce((SELECT id FROM staff WHERE n = 2), (SELECT id FROM staff WHERE n = 1), 2)
  UNION ALL SELECT 'agent', coalesce((SELECT min(id) FROM res_users WHERE active AND share),
                                     (SELECT id FROM staff WHERE n = 2), 2)
  UNION ALL SELECT 'importer', 1;
CREATE FUNCTION pg_temp.synth_bases(tbls text[]) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE t text; s text; m bigint; l bigint;
BEGIN
  FOREACH t IN ARRAY tbls LOOP
    CONTINUE WHEN to_regclass(t) IS NULL;
    EXECUTE format('SELECT coalesce(max(id), 0) FROM %I', t) INTO m;
    s := pg_get_serial_sequence(t, 'id');
    IF s IS NOT NULL THEN EXECUTE format('SELECT last_value FROM %s', s) INTO l; END IF;
    INSERT INTO synth_base VALUES (t, GREATEST(m, coalesce(l, 0)));
  END LOOP;
END $f$;

-- Rows with local ids: shifted past the base, then inserted. A column the database lacks is left out.
CREATE FUNCTION pg_temp.synth_load(tbl text, refs jsonb, data jsonb) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE have text[]; lost text[]; list text; company bigint; odk bigint;
BEGIN
  IF to_regclass(tbl) IS NULL THEN
    RAISE NOTICE '%: not in this database (its Gen 1 module is not installed): % rows left out',
      tbl, jsonb_array_length(data);
    RETURN;
  END IF;
  SELECT min(id) INTO company FROM res_company;
  IF to_regclass('g2p_import_source') IS NOT NULL THEN
    EXECUTE $q$SELECT min(id) FROM g2p_import_source t
                WHERE coalesce(to_jsonb(t)->'name'->>'en_US', to_jsonb(t)->>'name') = 'ODK'$q$ INTO odk;
  END IF;
  SELECT jsonb_agg(e || coalesce((
           SELECT jsonb_object_agg(r.key, CASE
                    WHEN e->>r.key IS NULL THEN 'null'::jsonb
                    WHEN r.value #>> '{}' = '@company' THEN to_jsonb(company)
                    WHEN r.value #>> '{}' = '@odk' THEN to_jsonb(odk)
                    WHEN r.value #>> '{}' = '@user' THEN (SELECT to_jsonb(u.id) FROM synth_users u WHERE u.role = e->>r.key)
                    -- a farmer's unique_id and farmer_id, made from its record id
                    WHEN r.value #>> '{}' IN ('@unique', '@farmer') THEN to_jsonb(
                      CASE r.value #>> '{}' WHEN '@farmer' THEN 'FR-' ELSE '' END || '8' || lpad(((e->>r.key)::bigint
                        + (SELECT base FROM synth_base WHERE synth_base.tbl = 'res_partner'))::text, 9, '0'))
                    ELSE to_jsonb((e->>r.key)::bigint + (SELECT base FROM synth_base WHERE synth_base.tbl = r.value #>> '{}'))
                  END) FROM jsonb_each(refs) r), '{}'))
    INTO data FROM jsonb_array_elements(data) e;
  SELECT array_agg(a.attname::text ORDER BY a.attnum) INTO have FROM pg_attribute a
   WHERE a.attrelid = tbl::regclass AND a.attnum > 0 AND NOT a.attisdropped
     AND a.attname IN (SELECT jsonb_object_keys(data->0));
  SELECT array_agg(k) INTO lost FROM jsonb_object_keys(data->0) k
   WHERE NOT k = ANY(have) AND EXISTS (SELECT 1 FROM jsonb_array_elements(data) e WHERE e->>k IS NOT NULL);
  IF lost IS NOT NULL THEN
    RAISE NOTICE '%: this database has no column %: left out', tbl, lost;
  END IF;
  SELECT string_agg(format('%I', c), ', ') INTO list FROM unnest(have) c;
  EXECUTE format('INSERT INTO %I (%s) SELECT %s FROM jsonb_populate_recordset(NULL::%I, $1)', tbl, list, list, tbl)
    USING data;
END $f$;

-- The list ids the file points at must stand for the same value here: the same name (kebeles: and code)
CREATE FUNCTION pg_temp.synth_check(tbl text, col text, data jsonb) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE n int; example text;
BEGIN
  EXECUTE format($q$
    SELECT count(*), min(format('id %%s: %%s in the lists, %%s here', e->>'id', e->>%L, coalesce(h.v, 'nothing')))
      FROM jsonb_array_elements($1) e
      LEFT JOIN LATERAL (SELECT coalesce(to_jsonb(t)->%L->>'en_US', to_jsonb(t)->>%L) AS v
                           FROM %I t WHERE t.id = (e->>'id')::int) h ON true
     WHERE h.v IS DISTINCT FROM e->>%L$q$, col, col, col, tbl, col) INTO n, example USING data;
  IF n > 0 THEN
    RAISE EXCEPTION '%: % ids the file uses stand for another value here (e.g. %). Export the lists from this database', tbl, n, example;
  END IF;
END $f$;
"""


# Odoo fills in some columns itself when it creates a record: stored computed fields, defaults and
# the user who created it. The load writes rows straight into the tables, so Odoo never does, and
# without them the records look wrong in Gen 1: the name search reads complete_name and finds nothing,
# and the farmer form shows no land totals. This sets them as Odoo would, on the rows this load added
# (ids from the table's base to base + the ids taken), and only where the column is there and empty.
FILL_FUNCTION = r"""
CREATE FUNCTION pg_temp.synth_fill(tbl text, col text, expr text, taken jsonb) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE lo bigint; hi bigint;
BEGIN
  IF to_regclass(tbl) IS NULL OR NOT EXISTS (
       SELECT 1 FROM pg_attribute WHERE attrelid = tbl::regclass AND attname = col AND attnum > 0 AND NOT attisdropped) THEN
    RETURN;
  END IF;
  SELECT b.base + 1, b.base + coalesce((taken->>synth_fill.tbl)::bigint, 0) INTO lo, hi
    FROM synth_base b WHERE b.tbl = synth_fill.tbl;
  EXECUTE format('UPDATE %I t SET %I = %s WHERE t.id BETWEEN $1 AND $2 AND t.%I IS NULL', tbl, col, expr, col) USING lo, hi;
END $f$;
"""

# (table, column, SQL expression for the value; "t" is the row being filled)
FILL = [
    # who created it: the importer, as the change log has it
    *[(t, c, "(SELECT id FROM synth_users WHERE role = 'importer')")
      for t in ("res_partner", "g2p_enumerator", "g2p_group_membership", "g2p_reg_id", "g2p_phone_number",
                "g2p_land_information", "g2p_crop_information", "g2p_livestock_information",
                "res_partner_change_request")
      for c in ("create_uid", "write_uid")],
    # computed and stored: res.partner
    ("res_partner", "complete_name", "btrim(t.name)"),
    ("res_partner", "partner_share", "true"),  # no internal user is linked to a registrant
    ("res_partner", "phone_sanitized", r"CASE WHEN t.phone ~ '^\+[0-9]{7,15}$' THEN t.phone END"),
    *[("res_partner", col, f"(SELECT coalesce(sum(l.total_land_area), 0) FROM g2p_land_information l "
                           f"WHERE l.partner_id = t.id{cond})")
      for col, cond in (("total_land_area", ""), ("total_land_owned_area", " AND l.ownership_type = 'owner'"),
                        ("total_land_rent_area", " AND l.ownership_type = 'tenant'"),
                        ("total_land_crop_sharing_area", " AND l.ownership_type = 'crop_share'"))],
    ("res_partner", "land_ownership",  # g2p_ati: owner, tenant, both (hybrid), else none
     "(SELECT CASE WHEN bool_or(l.ownership_type = 'owner') AND bool_or(l.ownership_type = 'tenant') THEN 'hybrid' "
     "WHEN bool_or(l.ownership_type = 'owner') THEN 'owner' WHEN bool_or(l.ownership_type = 'tenant') THEN 'tenant' END "
     "FROM g2p_land_information l WHERE l.partner_id = t.id)"),
    ("res_partner", "z_ind_grp_num_individuals",  # a household's members
     "CASE WHEN t.is_group THEN (SELECT count(*) FROM g2p_group_membership m "
     "WHERE m.\"group\" = t.id AND m.ended_date IS NULL) END"),
    # defaults: res.partner, as Odoo and the Gen 1 modules set them on create
    ("res_partner", "tz", "(SELECT tz FROM res_partner p WHERE p.is_registrant AND p.tz IS NOT NULL "
                          "GROUP BY tz ORDER BY count(*) DESC LIMIT 1)"),  # the one the others have
    ("res_partner", "color", "0"), ("res_partner", "message_bounce", "0"),
    ("res_partner", "supplier_rank", "0"), ("res_partner", "customer_rank", "0"),
    ("res_partner", "invoice_warn", "'no-message'"), ("res_partner", "is_published", "false"),
    ("res_partner", "plan_to_change_car", "false"), ("res_partner", "plan_to_change_bike", "false"),
    ("res_partner", "calendar_last_notif_ack", "now() AT TIME ZONE 'UTC'"),
    ("res_partner", "db_import", "'no'"), ("res_partner", "imported_record_state", "'draft'"),
    ("res_partner", "has_finance_access", "'no'"), ("res_partner", "is_consent_parent", "false"),
    ("res_partner", "eid", "'New'"),  # g2p_enumerator's placeholder
    # computed and stored: the other records
    ("g2p_phone_number", "phone_sanitized", r"CASE WHEN t.phone_no ~ '^\+[0-9]{7,15}$' THEN t.phone_no END"),
    ("g2p_group_membership", "is_ended", "t.ended_date IS NOT NULL AND t.ended_date <= now()"),
    ("g2p_group_membership", "status", "CASE WHEN t.ended_date IS NULL OR t.ended_date > now() THEN 'active' "
                                       "ELSE 'inactive' END"),
]


def sql_value(v):
    if isinstance(v, (datetime.date, datetime.datetime)):
        return v.isoformat(sep=" ") if isinstance(v, datetime.datetime) else v.isoformat()
    return v


def dollar(data):
    while True:
        tag = "d" + secrets.token_hex(4)
        if f"${tag}$" not in data:
            return f"${tag}${data}${tag}$"


def text(v):
    return "'" + str(v).replace("'", "''") + "'"


def write_sql(path, gen: Generator, header, history=None):
    parts = [header, "\\set ON_ERROR_STOP on", "BEGIN;", FUNCTIONS]

    def call(body):
        parts.append(f"DO {dollar(f'BEGIN PERFORM {body}; END')};")

    parts.append("\n-- The code lists: the ids used must be the same values here")
    for key, ids in sorted(gen.lists.used.items()):
        col = "name"
        rows = [{"id": int(r["id"]), col: r[col]} for r in gen.lists.rows[key] if int(r["id"]) in ids]
        call(f"pg_temp.synth_check({text(Lists.TABLES[key])}, {text(col)}, {dollar(json.dumps(rows, ensure_ascii=False))}::jsonb)")
    if gen.lists.rows["genders"]:
        used = sorted({r["gender"] for r in gen.rows["res_partner"] if r.get("gender")})
        rows = [{"id": int(g["id"]), "value": g["value"]} for g in gen.lists.rows["genders"] if g["value"] in used]
        call(f"pg_temp.synth_check('gender_type', 'value', {dollar(json.dumps(rows))}::jsonb)")

    with_id = [t for t, refs in TABLES.items() if "id" in refs]
    call(f"pg_temp.synth_bases(ARRAY[{', '.join(text(t) for t in with_id)}])")
    for table, refs in TABLES.items():
        rows = gen.rows.get(table, [])
        if not rows:
            continue
        parts.append(f"\n-- {table}: {len(rows)} rows")
        keys = list(dict.fromkeys(k for r in rows for k in r))
        for i in range(0, len(rows), 1000):
            data = json.dumps([{k: sql_value(r.get(k)) for k in keys} for r in rows[i:i + 1000]],
                              ensure_ascii=False, separators=(",", ":"))
            call(f"pg_temp.synth_load({text(table)}, {dollar(json.dumps(refs))}::jsonb, {dollar(data)}::jsonb)")

    # Ids taken, also by records that the history deletes again (they are only in the change log)
    taken = json.dumps({t: gen.ids.n[t] for t in with_id})
    parts.append("\n-- Odoo's id sequences: past the ids taken")
    parts.append(f"""DO $$ DECLARE t text; s text; n jsonb := '{taken}'; BEGIN
  FOREACH t IN ARRAY ARRAY[{', '.join(text(t) for t in with_id)}] LOOP
    s := CASE WHEN to_regclass(t) IS NOT NULL THEN pg_get_serial_sequence(t, 'id') END;
    IF s IS NOT NULL THEN
      EXECUTE format('SELECT setval(%L, GREATEST((SELECT coalesce(max(id), 1) FROM %I), (SELECT last_value FROM %s), %s))',
                     s, t, s, (SELECT base FROM synth_base WHERE tbl = t) + coalesce((n->>t)::int, 0));
    END IF;
  END LOOP;
END $$;""")
    parts.append("\n-- What Odoo fills in when it creates a record: computed fields, defaults and the creator")
    parts.append(FILL_FUNCTION)
    for table, col, expr in FILL:
        if gen.rows.get(table):
            call(f"pg_temp.synth_fill({text(table)}, {text(col)}, {dollar(expr)}, {text(taken)}::jsonb)")
    parts.append(f"""DO $$ DECLARE b bigint; BEGIN
  SELECT base INTO b FROM synth_base WHERE tbl = 'res_partner';
  RAISE NOTICE 'Made-up farmers and households: res_partner ids % to % (local id n is id %+n)',
    b + 1, b + {gen.ids.n['res_partner']}, b;
END $$;""")
    parts.append("COMMIT;\n")
    if history is not None:
        parts.append(audit_sql(history))
    Path(path).write_text("\n".join(parts), encoding="utf-8")


# The change log goes into Gen 1's audit database, a database of its own: psql connects to it
# after the farmers are in, with what it needs from the farmer database in psql variables.
AUDIT_TABLES = r"""
-- Gen 1's audit tables, as g2p_ati_change_tracking makes them (models/database_config.py)
SET client_min_messages = warning;
CREATE TABLE IF NOT EXISTS g2p_change_log (
  id SERIAL PRIMARY KEY, name TEXT, model_id INTEGER, model_name VARCHAR(255), model_model VARCHAR(255),
  res_id INTEGER, user_id INTEGER, method VARCHAR(64), log_type VARCHAR(10), http_session_id INTEGER,
  http_request_id INTEGER, create_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP, write_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
  create_uid INTEGER, write_uid INTEGER);
CREATE TABLE IF NOT EXISTS g2p_change_log_line (
  id SERIAL PRIMARY KEY, log_id INTEGER REFERENCES g2p_change_log(id) ON DELETE CASCADE, field_id INTEGER,
  field_name VARCHAR(255), field_description VARCHAR(255), old_value TEXT, new_value TEXT, old_value_text TEXT,
  new_value_text TEXT, create_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP, write_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
  create_uid INTEGER, write_uid INTEGER);
CREATE INDEX IF NOT EXISTS idx_g2p_change_log_res_id ON g2p_change_log(res_id);
CREATE INDEX IF NOT EXISTS idx_g2p_change_log_line_log_id ON g2p_change_log_line(log_id);
RESET client_min_messages;

-- What the farmer database gave: its ids, users, models and fields; and where this database's ids start
CREATE TEMP TABLE synth_ctx AS SELECT
  :'synth_bases'::jsonb AS bases, :'synth_users'::jsonb AS users, :'synth_models'::jsonb AS models,
  :'synth_fields'::jsonb AS fields,
  GREATEST((SELECT coalesce(max(id), 0) FROM g2p_change_log),
           (SELECT last_value FROM pg_sequences WHERE schemaname = 'public' AND sequencename = 'g2p_change_log_id_seq'),
           0) AS log_base,
  GREATEST((SELECT coalesce(max(id), 0) FROM g2p_change_log_line),
           (SELECT last_value FROM pg_sequences WHERE schemaname = 'public' AND sequencename = 'g2p_change_log_line_id_seq'),
           0) AS line_base,
  (SELECT coalesce(max(http_request_id), 0) FROM g2p_change_log) AS request_base,
  (SELECT coalesce(max(http_session_id), 0) FROM g2p_change_log) AS session_base;

CREATE FUNCTION pg_temp.synth_logs(data jsonb) RETURNS void LANGUAGE sql AS $f$
  INSERT INTO g2p_change_log (id, name, model_id, model_name, model_model, res_id, user_id, method, log_type,
                              http_session_id, http_request_id, create_date, write_date, create_uid, write_uid)
  SELECT c.log_base + (e->>'id')::bigint, e->>'name', (c.models->(e->>'model')->>0)::int,
         c.models->(e->>'model')->>1, e->>'model', (e->>'res_id')::bigint + (c.bases->>(e->>'table'))::bigint,
         (c.users->>(e->>'user'))::int, e->>'method', e->>'log_type', c.session_base + (e->>'session')::int,
         c.request_base + (e->>'request')::int, (e->>'at')::timestamp, (e->>'at')::timestamp,
         (c.users->>(e->>'user'))::int, (c.users->>(e->>'user'))::int
    FROM synth_ctx c, jsonb_array_elements(data) e
$f$;

CREATE FUNCTION pg_temp.synth_lines(data jsonb) RETURNS void LANGUAGE sql AS $f$
  INSERT INTO g2p_change_log_line (id, log_id, field_id, field_name, field_description, old_value, new_value,
                                   old_value_text, new_value_text, create_date, write_date, create_uid, write_uid)
  SELECT c.line_base + (e->>'id')::bigint, c.log_base + (e->>'log_id')::bigint,
         (c.fields->(e->>'model' || '.' || (e->>'field'))->>0)::int, e->>'field',
         coalesce(c.fields->(e->>'model' || '.' || (e->>'field'))->>1, e->>'field'),
         e->>'old_value', e->>'new_value', e->>'old_value_text', e->>'new_value_text',
         (e->>'at')::timestamp, (e->>'at')::timestamp, (c.users->>(e->>'user'))::int, (c.users->>(e->>'user'))::int
    FROM synth_ctx c, jsonb_array_elements(data) e
$f$;
"""

# Run in the farmer database after COMMIT: what the audit part needs, as psql variables
AUDIT_VARIABLES = """SELECT (SELECT jsonb_object_agg(tbl, base) FROM synth_base)::text AS synth_bases,
       (SELECT jsonb_object_agg(role, id) FROM synth_users)::text AS synth_users,
       coalesce((SELECT jsonb_object_agg(m.model, jsonb_build_array(m.id,
                  coalesce(to_jsonb(m)->'name'->>'en_US', to_jsonb(m)->>'name')))
                   FROM ir_model m WHERE m.model = ANY(%(models)s)), '{}')::text AS synth_models,
       coalesce((SELECT jsonb_object_agg(f.model || '.' || f.name, jsonb_build_array(f.id,
                  coalesce(to_jsonb(f)->'field_description'->>'en_US', to_jsonb(f)->>'field_description')))
                   FROM ir_model_fields f WHERE f.model = ANY(%(models)s)), '{}')::text AS synth_fields
\\gset"""


def audit_sql(history) -> str:
    models = "ARRAY[" + ", ".join(text(m) for m in sorted({lg["model"] for lg in history.logs})) + "]::text[]"
    parts = ["\n-- ===== The change log: into Gen 1's audit database, given as -v audit='<connection>' ====="
             f"\n-- {len(history.logs)} changes, {len(history.lines)} field lines",
             AUDIT_VARIABLES.replace("%(models)s", models),
             "\\if :{?audit}",
             "\\echo 'Connecting to the audit database for the change log'",
             "\\connect :audit",
             "\\set ON_ERROR_STOP on",
             "BEGIN;", AUDIT_TABLES]
    for name, rows in (("synth_logs", history.logs), ("synth_lines", history.lines)):
        for i in range(0, len(rows), 2000):
            data = json.dumps(rows[i:i + 2000], ensure_ascii=False, separators=(",", ":"), default=str)
            parts.append(f"SELECT pg_temp.{name}({dollar(data)}::jsonb) \\g /dev/null")
    parts.append("""SELECT setval(pg_get_serial_sequence('g2p_change_log', 'id'), (SELECT max(id) FROM g2p_change_log)) \\g /dev/null
SELECT setval(pg_get_serial_sequence('g2p_change_log_line', 'id'), (SELECT max(id) FROM g2p_change_log_line)) \\g /dev/null
SELECT format('Change log: g2p_change_log ids %s to %s', log_base + 1, log_base + """ + str(len(history.logs))
                 + """) AS done FROM synth_ctx \\gset
\\echo :done
COMMIT;
\\else
\\echo 'No audit database given (psql -v audit=...): the change log was not loaded. The farmers are in.'
\\endif
""")
    return "\n".join(parts)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--openg2p-data", required=True, type=Path, help="a clone of github.com/OpenG2P/openg2p-data")
    ap.add_argument("--lists", required=True, type=Path,
                    help="the folder export-gen1-lists wrote, from the database you will load into")
    ap.add_argument("--copies", type=int, default=1,
                    help="the people over again, with other first names (1: about 500 people)")
    ap.add_argument("--region", help="only this region (its name or code)")
    ap.add_argument("--messy", type=float, default=0.0,
                    help="share of people given one problem the migration must handle (e.g. 0.1)")
    ap.add_argument("--no-history", action="store_true",
                    help="no change log or update requests, only the records as they are")
    ap.add_argument("--enumerators", type=int, default=6)
    ap.add_argument("--seed", type=int, default=1, help="the same seed makes the same data")
    ap.add_argument("--out", default="synthetic-gen1.sql")
    args = ap.parse_args(argv)

    rng = random.Random(args.seed)
    lists = Lists(args.lists)
    if not lists.rows["regions"]:
        ap.error(f"{args.lists}: no 01_regions.csv. Give the folder export-gen1-lists wrote")
    boundaries = args.openg2p_data / "packs" / "ETH" / "boundaries"
    places = Places(lists, boundaries if boundaries.exists() else None, args.region, rng)
    individuals, households = people(args.openg2p_data)
    Generator.first_names = sorted({p["first_name"] for p in individuals})
    Generator.male_names = sorted({p["first_name"] for p in individuals if p["gender"] == "MALE"})
    gen = Generator(args, lists, places, rng)
    gen.run(individuals, households, args.copies)
    history = None
    if not args.no_history:
        history = History(gen, rng, args.messy)
        history.run()

    farmers = [r for r in gen.rows["res_partner"] if not r["is_group"]]
    groups = len(gen.rows["res_partner"]) - len(farmers)
    header = "\n".join([
        "-- Made-up Gen 1 farmers (helper-scripts/synthetic-gen1), people from openg2p-data",
        f"-- Made {datetime.datetime.now(datetime.timezone.utc):%Y-%m-%d %H:%M} UTC, seed {args.seed}: "
        f"{len(farmers)} people, {groups} households. Marked res_partner.comment = '{MARK}'",
        *(["-- Load: psql -X -v ON_ERROR_STOP=1 -v audit='<Gen 1 audit database>' -f <this file> \"<Gen 1 test database>\"",
            "-- The farmers load in one transaction, then the change log in another, in the audit database",
            "-- (left out without -v audit)"] if history else
          ["-- Load: psql -X -v ON_ERROR_STOP=1 -f <this file> \"<Gen 1 test database>\"   (one transaction)"])])
    write_sql(args.out, gen, header, history)

    if gen.cases:
        cases_path = Path(args.out).with_suffix(".cases.csv")
        with open(cases_path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, ["case", "local_id", "name", "detail"])
            w.writeheader()
            w.writerows(gen.cases)

    print(f"{args.out}: {len(farmers)} people ({sum(r['is_farmer'] == 'yes' for r in farmers)} farmers), "
          f"{groups} households", file=sys.stderr)
    for table in TABLES:
        print(f"  {table:52} {len(gen.rows.get(table, [])):>7} rows", file=sys.stderr)
    if history:
        methods = collections.Counter(lg["method"] for lg in history.logs)
        states = collections.Counter(r["state"] for r in history.requests)
        print(f"  change log (audit database): {len(history.logs)} changes ({dict(methods)}), "
              f"{len(history.lines)} field lines", file=sys.stderr)
        print(f"  update requests: {dict(states)}", file=sys.stderr)
    placed = places.found
    print(f"  map points: {placed['woreda']} in their woreda, {placed['zone']} in their zone, "
          f"{placed['region']} in their region, {placed['none']} none (no shape found)", file=sys.stderr)
    if gen.cases:
        print(f"  {len(gen.cases)} problems put in on purpose: {dict(collections.Counter(c['case'] for c in gen.cases))}"
              f", listed in {Path(args.out).with_suffix('.cases.csv')}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
