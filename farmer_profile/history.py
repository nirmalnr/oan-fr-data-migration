"""Farmer profile's (Gen1) record history, in the registry (Gen2). Run by history.py.

Two parts, both in the registry's database:

1. The archive. Every Gen1 change and field line (audit database: g2p_change_log,
   g2p_change_log_line) and every update request (res_partner_change_request) is copied
   unchanged into migration.gen1_change_log, gen1_change_log_line and gen1_change_request,
   with the registry record it is about. A photo is kept once (gen1_image); the four smaller
   copies Odoo makes of it are not.

2. The versions. Gen2 keeps a full copy of a record for each approved version
   (g2p_register_history_<register>); Gen1 kept field changes. For a farmer that was
   approved in Gen1, every change made from its first approval on becomes a version:
   - the record as it is now is the newest state; going back through the log, newest
     first, each change's old values are put back, which gives the record before it;
   - changes made in one Gen1 request (or by one user in one minute) are one version;
   - each state is run through the migration's own transform and the registry's insert
     hooks, as migrate.py does: a version has the values the migration would have written
     then;
   - the first version (baseline) is the record when its farmer was first approved (or
     when the log starts, for a farmer approved before it), then one version per change
     that changed the record in Gen2. The newest version is the record as it is.
   A record whose farmer was never approved (draft, rejected) gets one version, the record
   as migrated (version1). Every row written is in migration.history_version, so the
   delta and the health check do not take it for an edit made in the registry.

A household is done whole, as migrate.py does, and only when it is in the registry as
Gen1 has it now (its fingerprint): one that changed in Gen1 since is left for the next
delta run. One edited in the registry is left as it is (its history is the registry's).
"""
import collections
import copy
import enum
import hashlib
import json
import uuid

import psycopg2
import psycopg2.extras

from . import gen1_log as G
from . import load, source, tracking
from .transform import MIGRATED_BY, NAMESPACE, record_id

KINDS = {"farmer": "Farmer", "household": "Household", "solo_household": "Household", "member": "HouseholdMember",
         "solo_member": "HouseholdMember", "phone": "FarmerPhone", "land": "Land", "crop": "Crop",
         "livestock": "Livestock", "farm_inputs": "FarmInputs", "membership": "MembershipDetails"}
TABLES = {"Farmer": "g2p_register_farmers", "Household": "g2p_register_households",
          "HouseholdMember": "g2p_register_household_members", "FarmerPhone": "g2p_register_farmer_phones",
          "Land": "g2p_register_lands", "Crop": "g2p_register_crops", "Livestock": "g2p_register_livestocks",
          "FarmInputs": "g2p_register_farm_inputs", "MembershipDetails": "g2p_register_membership_details"}
HISTORY_COLUMNS = {"history_record_id", "tab_id", "section_id", "change_request_id", "submission_id",
                   "change_request_source", "is_primary_section", "subject_internal_record_id",
                   "approved_by", "approved_at"}
# What a version does not take from the state it shows: the record's identity and who made it,
# and the functional id the registry generated
# A migrated version is a change request (approved, with its values) that the history rows of its sections point
# to, as the registry's own edits are: the staff portal draws a version from its change request
CHANGE_REQUEST_TABLES = ("g2p_register_change_requests", "g2p_register_change_request_payloads")
# What the registry puts in a change request's search_text (after the record's name), for the records of each register:
# the values of these columns, in this order, the empty ones left out
SEARCH_KEYS = {
    "Farmer": ("functional_record_id", "first_name", "last_name", "foundational_id", "middle_name", "given_name", "gender",
               "birth_date", "marital_status", "occupation", "education_level", "language_spoken", "source_of_income",
               "national_id_masked", "disability_type", "latitude", "longitude", "altitude", "plus_code", "address_line_1",
               "address_line_2", "postal_code", "country_code"),
    "Household": ("functional_record_id", "record_name", "household_head", "latitude", "longitude", "altitude", "plus_code",
                  "address_line_1", "address_line_2", "postal_code", "country_code"),
    "HouseholdMember": ("first_name", "last_name", "foundational_id", "middle_name", "given_name", "gender", "birth_date",
                        "marital_status", "occupation", "education_level", "latitude", "longitude", "altitude", "plus_code",
                        "address_line_1", "address_line_2", "postal_code", "country_code", "is_disabled", "is_head",
                        "relationship_to_the_head"),
    "FarmerPhone": ("phone_type", "phone_number", "phone_e164"),
    "Land": ("land_ownership_type", "land_size", "unit", "current_land_use", "farming_type", "means_of_acquisition",
             "latitude", "longitude", "altitude", "plus_code", "address_line_1", "address_line_2", "postal_code",
             "country_code", "shape_type"),
    "Crop": ("commodity", "season", "end_use"),
    "Livestock": ("livestock_type", "breed", "head_count", "livestock_system"),
    "FarmInputs": ("water_source",),
    "MembershipDetails": ("primary_cooperative_name", "cooperative_union_name", "farmer_cluster_role")}
PARTNER = "farmer-profile-migration"  # change_requests.source_partner_id of what this migration wrote
KEEP_LIVE = {"internal_record_id", "functional_record_id", "created_by", "created_at", "last_approved_by",
             "last_approved_at"}
APPROVED = {"approved", "update_requested"}
# Gen1 model -> migrated_record kinds it can be (tried in order)
GEN1_MODELS = {"res.partner": ("farmer", "household"), "g2p.group.membership": ("member",),
               "g2p.phone.number": ("phone",), "g2p.land.information": ("land",), "g2p.crop.information": ("crop",)}

LOG_SQL = ("SELECT id, name, model_name, model_model, res_id, user_id, method, log_type, http_session_id, "
           "http_request_id, create_date FROM g2p_change_log ORDER BY id")
# Lines are only added in Gen1: a rerun reads the ones after the last it has
LINE_SQL = ("SELECT id, log_id, field_id, field_name, field_description, old_value, new_value, old_value_text, "
            "new_value_text, create_date FROM g2p_change_log_line WHERE id > %s ORDER BY id")
REQUEST_SQL = ("SELECT id, partner_id, name, state, request_source, requested_by, validator, new_values::text AS "
               "new_values, update_message, replace_related_records, validated_on, create_date "
               "FROM res_partner_change_request ORDER BY id")


class SetupError(Exception):
    pass


def history_id(kind, odoo_id, version) -> str:
    return str(uuid.uuid5(NAMESPACE, f"farmer-profile/history/{kind}/{odoo_id}/{version}"))


def rows(conn, sql, params=None):
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def one(conn, sql, params=None):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        r = cur.fetchone()
        return r[0] if r else None


def table_exists(conn, schema, table):
    return bool(one(conn, "SELECT to_regclass(%s)", (f"{schema}.{table}",)))


def stream(conn, sql, size, params=None):
    with conn.cursor(name=f"stream_{uuid.uuid4().hex[:8]}", cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.itersize = size
        cur.execute(sql, params)
        batch = []
        for r in cur:
            batch.append(r)
            if len(batch) >= size:
                yield batch
                batch = []
        if batch:
            yield batch


# -- the registry: where each register's versions go ------------------------------------------

def section_fields(schema, columns) -> set | None:
    """The register columns a section draws, from its UI schema (every widget-data-path, <register id>.<field> or
    <field>, and the columns of a table); None when the section has no schema: it is taken to draw them all."""
    if isinstance(schema, str):
        try:
            schema = json.loads(schema)
        except ValueError:
            schema = None
    if not schema:
        return None
    names = set()

    def walk(node):
        if isinstance(node, dict):
            for key in ("widget-data-path", "column-key"):
                if isinstance(node.get(key), str):
                    names.add(node[key].rsplit(".", 1)[-1])
            for child in node.values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)
    walk(schema)
    return names if columns is None else names & columns


class Register:
    """One register's tables, the section its versions are written under, and their subject."""

    def __init__(self, dst, mnemonic, defs):
        self.mnemonic = mnemonic
        self.register_id = defs[mnemonic]["register_id"]
        self.live = TABLES[mnemonic]
        self.history = self.live.replace("g2p_register_", "g2p_register_history_", 1)
        cols = {t: {r["column_name"]: r["data_type"] for r in rows(
            dst, "SELECT column_name, data_type FROM information_schema.columns "
                 "WHERE table_schema = 'public' AND table_name = %s", (t,))} for t in (self.live, self.history)}
        for t in (self.live, self.history):
            if not cols[t]:
                raise SetupError(f"{t} is not in the registry's database")
        missing = HISTORY_COLUMNS - set(cols[self.history])
        if missing:
            raise SetupError(f"{self.history} has no {', '.join(sorted(missing))}: not a register history table")
        self.columns = sorted((set(cols[self.live]) & set(cols[self.history])) - HISTORY_COLUMNS)
        self.json_columns = {c for c in self.columns if cols[self.live][c] in ("json", "jsonb")}
        # The sections that hold this register's records and are on a tab: the register's own first, then by tab
        # and section order (as the Staff Portal shows them). The first is where a version that is only a snapshot
        # (the baseline) is written; a change is written under each section whose fields it changed.
        found = rows(dst, """
            SELECT s.section_id, s.register_id, ts.tab_id, (s.section_register_id = s.register_id) AS is_primary,
                   to_jsonb(s) AS section
              FROM g2p_register_sections s
              JOIN g2p_register_ui_tab_sections ts ON ts.section_id = s.section_id
              JOIN g2p_register_ui_tabs t ON t.tab_id = ts.tab_id
             WHERE s.section_register_id = %s
             ORDER BY (s.register_id = %s) DESC, t.tab_order, ts.section_order, s.section_id""",
                     (self.register_id, self.register_id))
        if not found:
            raise SetupError(f"no section on a tab holds {mnemonic} records: cannot place its history")
        self.sections, seen = [], set()
        for f in found:
            if f["section_id"] in seen:
                continue
            seen.add(f["section_id"])
            data = f["section"] or {}
            self.sections.append({
                "section_id": f["section_id"], "tab_id": f["tab_id"], "subject_register_id": f["register_id"],
                "is_primary": f["is_primary"],
                "is_list": bool(data.get("is_list")) if "is_list" in data else not f["is_primary"],
                "fields": section_fields(data.get("section_ui_schema"), set(self.columns))})
            # the Summary (the header card) draws the record's name and approval: the registry writes no version of
            # it for an edit, only of the section that changed
            drawn = section_fields(data.get("section_ui_schema"), None)  # as named: not only the history's columns
            self.sections[-1]["is_header"] = bool(drawn) and {"record_name", "last_approved_at"} <= drawn
        # The columns no section but the Summary draws: a change to them is not a version (nothing shows it in the
        # portal), so the newest version may not have the record's value of them
        body = [sec["fields"] for sec in self.sections if not sec["is_header"]]
        self.undrawn = set() if any(f is None for f in body) else set(self.columns).union(*body) - set().union(*body)
        first = self.sections[0]
        self.section_id, self.tab_id = first["section_id"], first["tab_id"]
        self.is_primary = first["is_primary"]
        # The subject of a section: the record of the register the section is in (the farmer for a land, the
        # household for a member), up the link_internal_record_id chain. A section of this register can be shown
        # under another register's page (the farmer's personal details on the household's Farmer tab): its
        # versions belong to that page's record, so each section has its own subject, as the registry stamps it.
        by_id = {d["register_id"]: m for m, d in defs.items()}
        for sec in self.sections:
            sec["subject"] = self._subject_expr(sec["subject_register_id"], by_id, defs)
        self.subject_register = by_id.get(first["subject_register_id"], first["subject_register_id"])
        self.subject = first["subject"]

    def _subject_expr(self, target, by_id, defs) -> str:
        """SQL (over live) for the record, in the register `target`, that a record of this register is under."""
        name = by_id.get(target, target)
        current, expr, depth = self.register_id, "live.internal_record_id", 0
        while current != target:
            if depth == 0:
                expr = "live.link_internal_record_id"
            else:
                table = TABLES.get(by_id.get(current))
                if not table:
                    raise SetupError(f"cannot follow {self.mnemonic} up to {name}")
                expr = (f"(SELECT p{depth}.link_internal_record_id FROM {table} p{depth} "
                        f"WHERE p{depth}.internal_record_id = {expr})")
            current = defs[by_id[current]]["master_register_id"] if current in by_id else None
            depth += 1
            if current is None or depth > 6:
                raise SetupError(f"{self.mnemonic} is not under {name}")
        return expr

    def compare(self, alias, leave_out=()):
        return ", ".join(self.compared(alias, c) for c in self.columns if c not in leave_out)

    def compared(self, alias, column):
        if column in self.json_columns:
            return f"{alias}.{column}::text"
        if column == "record_name" and "functional_record_id" in self.columns:
            # the registry appends the record's number to its name when it gives the number out, after a history
            # version was written: the name without the number is what is compared
            number = f"{alias}.functional_record_id"
            return (f"CASE WHEN {number} IS NOT NULL AND right({alias}.record_name, length({number}) + 1) = ' ' || {number} "
                    f"THEN left({alias}.record_name, length({alias}.record_name) - length({number}) - 1) "
                    f"ELSE {alias}.record_name END")
        return f"{alias}.{column}"


def registers(dst) -> dict:
    for t in ("g2p_register_definitions", "g2p_register_sections", "g2p_register_ui_tabs", "g2p_register_ui_tab_sections",
              *CHANGE_REQUEST_TABLES):
        if not table_exists(dst, "public", t):
            raise SetupError(f"{t} is not in the target database: is TARGET_DSN the registry?")
    defs = {r["register_mnemonic"]: r for r in rows(
        dst, "SELECT register_id, register_mnemonic, master_register_id FROM g2p_register_definitions")}
    for m in TABLES:
        if m not in defs:
            raise SetupError(f"register {m} is not defined in the registry")
    return {m: Register(dst, m, defs) for m in TABLES}


# -- 1. the archive ---------------------------------------------------------------------------

def require_audit(audit):
    for t in ("g2p_change_log", "g2p_change_log_line"):
        if not table_exists(audit, "public", t):
            raise SetupError(f"{t} is not in the audit database: is AUDIT_DSN farmer profile's audit database?")


def gen1_records(dst) -> dict:
    """(kind, Odoo id) -> registry id, for the kinds a Gen1 change can be about."""
    wanted = sorted({k for ks in GEN1_MODELS.values() for k in ks})
    return {(r["kind"], r["odoo_id"]): r["gen2_id"] for r in rows(
        dst, "SELECT kind, odoo_id, gen2_id FROM migration.migrated_record WHERE kind = ANY(%s)", (wanted,))}


def resolve(records, model, res_id):
    """(kind, gen2_id, status) of a Gen1 change about (model, res_id)."""
    kinds = GEN1_MODELS.get(model)
    if not kinds:
        return None, None, "other_model"
    for kind in kinds:
        gen2 = records.get((kind, res_id))
        if gen2:
            return kind, gen2, "linked"
    return None, None, "not_migrated"


def users(src) -> dict:
    """Gen1 user id -> {id, login, share}."""
    if not table_exists(src, "public", "res_users"):
        return {}
    out = {r["id"]: r for r in rows(src, "SELECT id, login, coalesce(share, false) AS share FROM res_users")}
    src.rollback()
    return out


def _image(line, seen):
    """A photo's line: the largest size is kept once, by its sha256; the smaller copies are not."""
    name = line["field_name"] or ""
    if G.IMAGE_RESIZED.match(name):
        return {**line, "old_value": None, "new_value": None, "old_value_text": None, "new_value_text": None,
                "values_kept": "resized"}, []
    if name != G.IMAGE_KEPT:
        return {**line, "values_kept": None}, []
    out, images = {**line, "values_kept": "sha256"}, []
    for side in ("old", "new"):
        value = line[f"{side}_value"]
        if value in (None, "", "false", "False"):
            continue
        digest = hashlib.sha256(value.encode()).hexdigest()
        if digest not in seen:
            seen.add(digest)
            images.append((digest, value, line["id"]))
        out[f"{side}_value"] = out[f"{side}_value_text"] = f"sha256:{digest}"
    return out, images


def archive_log(dst, audit, src, run_id, size, log) -> collections.Counter:
    require_audit(audit)
    records = gen1_records(dst)
    logins = {i: u["login"] for i, u in users(src).items()} if src else {}
    counts = collections.Counter()
    for batch in stream(audit, LOG_SQL, size):
        values = []
        for r in batch:
            kind, gen2, status = resolve(records, r["model_model"], r["res_id"])
            counts[status] += 1
            values.append((r["id"], r["model_model"], r["model_name"], r["res_id"], r["name"], r["method"], r["log_type"],
                           r["user_id"], logins.get(r["user_id"]), r["http_session_id"], r["http_request_id"],
                           r["create_date"], kind, gen2, status, run_id))
        with dst.cursor() as cur:
            psycopg2.extras.execute_values(cur, """
                INSERT INTO migration.gen1_change_log (gen1_log_id, model, model_name, res_id, name, method, log_type,
                       gen1_user_id, user_login, http_session_id, http_request_id, changed_at, kind, gen2_id, status,
                       run_id) VALUES %s
                ON CONFLICT (gen1_log_id) DO UPDATE SET kind = EXCLUDED.kind, gen2_id = EXCLUDED.gen2_id,
                       status = EXCLUDED.status, user_login = EXCLUDED.user_login, run_id = EXCLUDED.run_id
                 WHERE (gen1_change_log.kind, gen1_change_log.gen2_id, gen1_change_log.status, gen1_change_log.user_login)
                       IS DISTINCT FROM (EXCLUDED.kind, EXCLUDED.gen2_id, EXCLUDED.status, EXCLUDED.user_login)""", values)
        dst.commit()
    seen = _hashes(dst)
    lines = kept = 0
    after = one(dst, "SELECT coalesce(max(gen1_line_id), 0) FROM migration.gen1_change_log_line")
    for batch in stream(audit, LINE_SQL, size, (after,)):
        values, images = [], []
        for r in batch:
            line, found = _image(r, seen)
            images += found
            values.append((line["id"], line["log_id"], line["field_id"], line["field_name"], line["field_description"],
                           line["old_value"], line["new_value"], line["old_value_text"], line["new_value_text"],
                           line["values_kept"], line["create_date"], run_id))
        with dst.cursor() as cur:
            if images:
                psycopg2.extras.execute_values(cur, "INSERT INTO migration.gen1_image (sha256, value, first_line_id) "
                                                    "VALUES %s ON CONFLICT DO NOTHING", images)
            psycopg2.extras.execute_values(cur, """
                INSERT INTO migration.gen1_change_log_line (gen1_line_id, gen1_log_id, field_id, field_name,
                       field_description, old_value, new_value, old_value_text, new_value_text, values_kept, changed_at,
                       run_id)
                VALUES %s ON CONFLICT (gen1_line_id) DO NOTHING""", values)
        dst.commit()
        lines += len(batch)
        kept += len(images)
    log.info("Gen1 changes archived: %d (%s), %d field lines, %d new distinct photos", sum(counts.values()),
             ", ".join(f"{s} {n}" for s, n in sorted(counts.items())), lines, kept)
    return counts


def _hashes(dst) -> set:
    with dst.cursor() as cur:
        cur.execute("SELECT sha256 FROM migration.gen1_image")
        return {r[0] for r in cur.fetchall()}


def archive_requests(dst, src, run_id, size, log) -> collections.Counter:
    if not table_exists(src, "public", "res_partner_change_request"):
        log.info("Gen1 update requests: res_partner_change_request is not in farmer profile, nothing to archive")
        return collections.Counter()
    records = gen1_records(dst)
    logins = {i: u["login"] for i, u in users(src).items()}
    counts = collections.Counter()
    for batch in stream(src, REQUEST_SQL, size):
        values = []
        for r in batch:
            kind, gen2, status = resolve(records, "res.partner", r["partner_id"])
            counts[status] += 1
            values.append((r["id"], r["partner_id"], r["name"], r["state"], r["request_source"],
                           logins.get(r["requested_by"]), logins.get(r["validator"]), r["new_values"],
                           r["update_message"], r["replace_related_records"], r["validated_on"], r["create_date"],
                           kind, gen2, status, run_id))
        with dst.cursor() as cur:
            psycopg2.extras.execute_values(cur, """
                INSERT INTO migration.gen1_change_request (gen1_request_id, partner_id, name, state, request_source,
                       requested_by, validator, new_values, update_message, replace_related_records, validated_on,
                       requested_at, kind, gen2_id, status, run_id) VALUES %s
                ON CONFLICT (gen1_request_id) DO UPDATE SET state = EXCLUDED.state, validator = EXCLUDED.validator,
                       validated_on = EXCLUDED.validated_on, kind = EXCLUDED.kind, gen2_id = EXCLUDED.gen2_id,
                       status = EXCLUDED.status, run_id = EXCLUDED.run_id
                 WHERE (gen1_change_request.state, gen1_change_request.validator, gen1_change_request.validated_on,
                        gen1_change_request.gen2_id, gen1_change_request.status)
                       IS DISTINCT FROM (EXCLUDED.state, EXCLUDED.validator, EXCLUDED.validated_on,
                        EXCLUDED.gen2_id, EXCLUDED.status)""",
                values, template="(%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s, %s)")
        dst.commit()
    src.rollback()
    log.info("Gen1 update requests archived: %d (%s)", sum(counts.values()),
             ", ".join(f"{s} {n}" for s, n in sorted(counts.items())))
    return counts


# -- 2. the versions --------------------------------------------------------------------------

class Group:
    """The changes of one Gen1 request (or one user's in one minute) to a household's records."""

    def __init__(self, key):
        self.key, self.logs = key, []

    @property
    def at(self):
        return min(lg["changed_at"] for lg in self.logs)

    @property
    def first_id(self):
        return min(lg["gen1_log_id"] for lg in self.logs)

    @property
    def user_id(self):
        return min(self.logs, key=lambda lg: lg["gen1_log_id"])["gen1_user_id"]


class Unit:
    """One household's records, its Gen1 changes, and the versions they make."""

    def __init__(self, unit, data, logs, lines, look):
        self.unit, self.now, self.look = unit, data, look
        by_key = collections.OrderedDict()
        for lg in sorted(logs, key=lambda x: (x["changed_at"], x["gen1_log_id"])):
            by_key.setdefault(G.group_key(lg), Group(G.group_key(lg))).logs.append(lg)
        self.groups = sorted(by_key.values(), key=lambda g: (g.at, g.first_id))
        self.group_of = {lg["gen1_log_id"]: i for i, g in enumerate(self.groups) for lg in g.logs}
        self.log_of = {lg["gen1_log_id"]: lg for lg in logs}
        self.lines = sorted(lines, key=lambda x: (self.group_of[x["gen1_log_id"]], x["gen1_log_id"], x["gen1_line_id"]))
        self.lines_of = collections.defaultdict(list)
        for ln in self.lines:
            self.lines_of[ln["gen1_log_id"]].append(ln)
        # the lines of one field of one record, oldest first: a fast log's old value is the one before
        self.history_of = collections.defaultdict(list)
        for ln in self.lines:
            lg = self.log_of[ln["gen1_log_id"]]
            if lg["method"] == "write":
                self.history_of[(lg["model"], lg["res_id"], ln["field_name"])].append(ln)
        self.used = {}

    # -- who approved what, and when

    def cutoffs(self) -> dict:
        """farmer Odoo id -> index of the group that first approved it, -1 when it was approved before
        the log starts, None when it was never approved."""
        out = {}
        for farmer in self.now["farmers"]:
            fid, first, states = farmer["id"], None, []
            for ln in self.history_of.get(("res.partner", fid, "state"), []):
                try:
                    states.append((self.group_of[ln["gen1_log_id"]], self.log_of[ln["gen1_log_id"]]["log_type"],
                                   G.parse(ln["old_value"], G.STR), G.parse(ln["new_value"], G.STR)))
                except G.Unparsed:
                    continue
            for lg in self._created(("res.partner", fid)):  # created approved (e.g. an ODK import)
                for ln in self.lines_of[lg["gen1_log_id"]]:
                    if ln["field_name"] == "state" and G.parse(ln["new_value"], G.STR) == "approved":
                        first = self.group_of[lg["gen1_log_id"]]
            approvals = [i for i, _, _, new in states if new == "approved"]
            if approvals and (first is None or min(approvals) < first):
                first = min(approvals)
            if first is None:
                full = [old for _, kind, old, _ in states if kind != "fast"]
                if (full and full[0] in APPROVED) or (not states and farmer["state"] in APPROVED):
                    first = -1
            out[fid] = first
        return out

    def _created(self, record):
        return [lg for lg in self.log_of.values() if (lg["model"], lg["res_id"]) == record and lg["method"] == "create"]

    # -- Gen1 as it was

    def _index(self, data):
        idx = {}
        for model, part in G.PARTS.items():
            for row in data[part]:
                idx[(model, row["id"])] = row
        return idx

    def revert(self, data, i):
        """The household before group i, from the household after it (changed in place)."""
        idx = self._index(data)
        for lg in sorted(self.groups[i].logs, key=lambda x: x["gen1_log_id"], reverse=True):
            record = (lg["model"], lg["res_id"])
            if lg["method"] == "create":
                self._drop(data, record)
                continue
            if lg["method"] != "write" or record not in idx:
                continue
            row = idx[record]
            fields = G.FIELDS.get(lg["model"], {})
            for ln in reversed(self.lines_of[lg["gen1_log_id"]]):
                if ln["field_name"] not in fields:
                    continue
                kind, target = fields[ln["field_name"]]
                old = ln["old_value"]
                if lg["log_type"] == "fast":
                    before = self.history_of[(lg["model"], lg["res_id"], ln["field_name"])]
                    k = before.index(ln)
                    if k == 0:
                        self.used[ln["gen1_line_id"]] = "old_value_unknown"
                        continue
                    old = before[k - 1]["new_value"]
                try:
                    value = G.parse(old, kind)
                except G.Unparsed:
                    self.used[ln["gen1_line_id"]] = "unparsed"
                    continue
                G.put(row, target, value, self.look, G.PARTS[lg["model"]], data, lg["res_id"])

    def _drop(self, data, record):
        model, res_id = record
        part = G.PARTS.get(model)
        if not part:
            return
        data[part] = [r for r in data[part] if r["id"] != res_id]
        if model == "res.partner":
            data["memberships"] = [m for m in data["memberships"] if m["farmer_id"] != res_id]

    # -- owners

    def owners(self) -> dict:
        """registry id -> the Gen1 farmers whose approval decides its versions."""
        d, out = self.now, {}
        for f in d["farmers"]:
            out[record_id("farmer", f["id"])] = [f["id"]]
            out[record_id("household", f"solo-{f['id']}")] = [f["id"]]
            out[record_id("member", f"solo-{f['id']}")] = [f["id"]]
        for part, kind in (("phones", "phone"), ("lands", "land"), ("crops", "crop"), ("livestock", "livestock")):
            for r in d[part]:
                out[record_id(kind, r["id"])] = [r["partner_id"]]
        for f in d["farmers"]:  # the farmer's farm inputs, when made
            out[record_id("farm_inputs", f["id"])] = [f["id"]]
            out[record_id("membership", f["id"])] = [f["id"]]
        for m in d["memberships"]:
            out[record_id("member", m["id"])] = [m["farmer_id"]]
            out.setdefault(record_id("household", m["household_id"]), []).append(m["farmer_id"])
        return out

    def line_record(self, lg) -> str | None:
        """The registry id a Gen1 line changes."""
        kind = {"res.partner": "farmer", "g2p.phone.number": "phone", "g2p.land.information": "land",
                "g2p.crop.information": "crop", "g2p.group.membership": "member"}.get(lg["model"])
        if kind:
            return record_id(kind, lg["res_id"])
        if lg["model"] == "g2p.reg.id":
            partner = next((r["partner_id"] for r in self.now["ids"] if r.get("id") == lg["res_id"]), None)
            return record_id("farmer", partner) if partner else None
        return None


def _plain(v):
    return v.value if isinstance(v, enum.Enum) else v


def finished(transformer, data) -> dict:
    """registry id -> (register, row): what migrate.py would write for this Gen1 state."""
    prepared = load.prepare(transformer(data))
    out = {}
    for table, (names, values) in prepared.items():
        if table not in TABLES.values():  # a draft farmer's rows (the farmer intake form): no history, it is no record yet
            continue
        register = next(m for m, t in TABLES.items() if t == table)
        for v in values:
            row = {n: _plain(x) for n, x in zip(names, v)}
            out[row["internal_record_id"]] = (register, row)
    return out


def _differs(a, b) -> list:
    return [c for c in a if c not in KEEP_LIVE and a.get(c) != b.get(c)]


def versions(u: Unit, transformer, live: dict, users_: dict, log_start, regs) -> list[dict]:
    """The history rows of one household: dicts with register, version, record, row values and who/when."""
    cut = u.cutoffs()
    owners = u.owners()
    n = len(u.groups)
    record_cut = {}
    for rid, farmers in owners.items():
        known = [cut.get(f) for f in farmers if cut.get(f) is not None]
        record_cut[rid] = min(known) if known else None
    needed = [c for c in record_cut.values() if c is not None]
    rows_at = {n - 1: finished(transformer, u.now)}
    lowest = min(needed, default=n - 1)
    data = u.now
    for i in range(n - 1, lowest, -1):
        data = copy.deepcopy(data)
        u.revert(data, i)
        rows_at[i - 1] = finished(transformer, data)
    current = rows_at[n - 1]
    out = []

    def subject_name(i, register, values):
        """The name of the record the version is of: its own, or its parent's for a list's records, as at that version."""
        if register in ("Farmer", "Household"):
            return record_name_of(register, values)
        parent = rows_at[i].get(values.get("link_internal_record_id"))
        if parent is None:
            return ""
        return record_name_of(parent[0], {**parent[1], "functional_record_id": live_of_parent(parent[1])})

    def live_of_parent(state):  # the registry's own number is not part of a state
        return (live.get(state.get("internal_record_id")) or {}).get("functional_record_id")

    def row_for(rid, i, version, by, at, source, log_ids, changed=None, action=None):
        """changed: the columns this version changed (None: all); action: ADD or UPDATE, for a change."""
        register, state = rows_at[i][rid]
        values = dict(live[rid])
        for c in _differs(state, current[rid][1]):
            values[c] = state[c]
        if "last_approved_by" in values:
            values["last_approved_by"], values["last_approved_at"] = by, at
        out.append({"record_name": subject_name(i, register, values), "register": register, "record": rid, "version": version, "values": values, "approved_by": by,
                    "approved_at": at, "source": source, "log_ids": log_ids, "changed": changed, "action": action,
                    "history_record_id": history_id(register, rid, version if version != "change" else f"g{log_ids[0]}")})

    def who(i):
        user = users_.get(u.groups[i].user_id)
        login = (user or {}).get("login") or f"farmer-profile-user-{u.groups[i].user_id}"
        return login, G.source_of(user)

    written = collections.defaultdict(set)  # group index -> records it made a version of
    no_section = collections.defaultdict(set)  # ... and those that changed nothing a section draws
    for rid in sorted(live):
        if rid not in current:
            continue
        c = record_cut.get(rid)
        if c is None:
            # the record as migrated; a delta that changes it later gives it a new one
            lv = live[rid]
            at = lv.get("last_approved_at") or lv.get("created_at")
            out.append({"register": current[rid][0], "record": rid, "version": "version1", "values": dict(lv),
                        "approved_by": lv.get("last_approved_by") or MIGRATED_BY, "approved_at": at, "source": "PARTNER",
                        "log_ids": None, "history_record_id": history_id(current[rid][0], rid, f"version1/{at}")})
            continue
        prev = rows_at[c].get(rid)
        if prev is not None:
            if c == -1:
                created = live[rid].get("created_at")
                at = max(log_start, created) if (log_start and created) else (log_start or created)
                if u.groups and at > u.groups[0].at:
                    at = u.groups[0].at
                row_for(rid, c, "baseline", MIGRATED_BY, at, "PARTNER", None)
            else:
                by, src = who(c)
                row_for(rid, c, "baseline", by, u.groups[c].at, src, sorted(lg["gen1_log_id"] for lg in u.groups[c].logs))
            written[c].add(rid)
            prev = prev[1]
        for i in range(c + 1, n):
            now = rows_at[i].get(rid)
            if now is None:
                continue
            if prev is None or _differs(now[1], prev):
                changed = None if prev is None else _differs(now[1], prev)
                if not sections_of(regs[now[0]], "change", changed):
                    no_section[i].add(rid)
                else:
                    by, src = who(i)
                    row_for(rid, i, "change", by, u.groups[i].at, src, sorted(lg["gen1_log_id"] for lg in u.groups[i].logs),
                            changed=changed, action="ADD" if prev is None else "UPDATE")
                    written[i].add(rid)
            prev = now[1]

    # what became of each line
    for ln in u.lines:
        if ln["gen1_line_id"] in u.used:
            continue
        lg = u.log_of[ln["gen1_log_id"]]
        i = u.group_of[ln["gen1_log_id"]]
        rid = u.line_record(lg)
        if lg["method"] == "read":
            reason = "not_a_change"
        elif not G.mapped(lg["model"], ln["field_name"]) or rid is None or \
                (lg["model"] == "res.partner" and lg["res_id"] not in cut):
            reason = "no_gen2_field"  # a household's own res.partner has no field the registry keeps
        elif rid not in record_cut or rid not in current:
            reason = "not_in_registry"  # e.g. a phone the migration left out
        elif record_cut[rid] is None:
            reason = "not_approved"
        elif i < record_cut[rid]:
            reason = "before_approval"
        else:
            reason = "version" if rid in written[i] else "no_section" if rid in no_section[i] else "no_gen2_change"
        u.used[ln["gen1_line_id"]] = reason
    return out


def _adapt(v, json_column):
    if v is None:
        return None
    if json_column or isinstance(v, (dict, list)):
        return psycopg2.extras.Json(v)
    return _plain(v)


def _json(value):
    return psycopg2.extras.Json(value, dumps=lambda o: json.dumps(o, default=str))


def change_request_id(register, subject, section_id, version) -> str:
    return str(uuid.uuid5(NAMESPACE, f"farmer-profile/change-request/{register}/{subject}/{section_id}/{version}"))


def sections_of(reg, version, changed) -> list:
    """The sections a version is written under: a snapshot (baseline, the record as migrated) under the register's
    first; a change under each section, other than the Summary, that draws a column it changed. None when it changed
    no column a section draws (there is nothing to show of it in the portal)."""
    if version != "change":
        return reg.sections[:1]
    changed = None if changed is None else set(changed)
    return [sec for sec in reg.sections if not sec["is_header"] and (
        sec["fields"] is None or (changed is None and sec["fields"]) or (changed and changed & sec["fields"]))]


def record_name_of(register, row) -> str:
    """The name the registry gives a change request: a farmer's first and last name, a household's head and number."""
    keys = ("household_head", "functional_record_id") if register == "Household" else ("first_name", "last_name")
    return " ".join(str(row[k]) for k in keys if row.get(k) not in (None, "")) or ("Farmer" if register == "Farmer" else "")


def search_text(register, row) -> str:
    return " ".join(str(_plain(row[k])) for k in SEARCH_KEYS[register] if row.get(k) not in (None, ""))


def required_columns(cur, table) -> set:
    cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = %s "
                "AND is_nullable = 'NO' AND column_default IS NULL", (table,))
    return {r[0] for r in cur.fetchall()}


def remove_changes(cur, regs, household_key):
    """What an earlier apply wrote for this household as versions of a change (its history rows and their change
    requests), so that they are written again as they are now. A snapshot (baseline, version1) is left."""
    for m, reg in regs.items():
        cur.execute(f"""SELECT h.history_record_id, h.change_request_id FROM {reg.history} h
                          JOIN migration.history_version v ON v.history_record_id = h.history_record_id
                         WHERE v.household_key = %s AND v.register = %s AND v.version = 'change'""", (household_key, m))
        found = cur.fetchall()
        if not found:
            continue
        cur.execute(f"DELETE FROM {reg.history} WHERE history_record_id = ANY(%s)", ([r[0] for r in found],))
        cur.execute("DELETE FROM migration.history_version WHERE history_record_id = ANY(%s)", ([r[0] for r in found],))
        requests = sorted({r[1] for r in found if r[1]})
        if requests:  # only those this migration made, and no history row still points at
            cur.execute("""DELETE FROM g2p_register_change_request_payloads WHERE change_request_id IN
                             (SELECT change_request_id FROM g2p_register_change_requests
                               WHERE change_request_id = ANY(%s) AND source_partner_id = %s)""", (requests, PARTNER))
            cur.execute("DELETE FROM g2p_register_change_requests WHERE change_request_id = ANY(%s) "
                        "AND source_partner_id = %s", (requests, PARTNER))


def write(dst, regs, household_key, out, used, run_id):
    """One household's history rows, change requests and lines' fates, in the caller's transaction."""
    with dst.cursor() as cur:
        remove_changes(cur, regs, household_key)
        requests = {}  # change request id -> its row, and the payload's records
        for register, reg in regs.items():
            mine = [v for v in out if v["register"] == register]
            if not mine:
                continue
            ids = sorted({v["record"] for v in mine})
            subjects = {}  # the subject expression -> record id -> the record it is under
            for expr in sorted({sec["subject"] for sec in reg.sections}):
                cur.execute(f"SELECT live.internal_record_id, {expr} FROM {reg.live} live "
                            f"WHERE live.internal_record_id = ANY(%s)", (ids,))
                subjects[expr] = dict(cur.fetchall())
            cols = reg.columns
            history, written = [], []
            for v in mine:
                for sec in sections_of(reg, v["version"], v.get("changed")):
                    subject = subjects[sec["subject"]]
                    if subject.get(v["record"]) is None:
                        continue  # a section shown on another register's page: no such page for a record not under one
                    cr = None
                    if v["version"] == "change":
                        cr = change_request_id(register, subject.get(v["record"]), sec["section_id"], f"g{v['log_ids'][0]}")
                        hid = history_id(register, v["record"], f"g{v['log_ids'][0]}/{sec['section_id']}")
                        fields = cols if (sec["is_list"] or sec["fields"] is None) else sorted(sec["fields"])
                        record = {"internal_record_id": v["record"],
                                  **{c: _plain(v["values"].get(c)) for c in fields}}
                        if sec["is_list"]:
                            record["edit_action"] = v.get("action") or "UPDATE"
                            record["link_internal_record_id"] = v["values"].get("link_internal_record_id")
                        entry = requests.setdefault(cr, {
                            "row": {"change_request_id": cr, "register_id": sec["subject_register_id"],
                                    "tab_id": sec["tab_id"], "section_id": sec["section_id"],
                                    "section_register_id": reg.register_id,
                                    "internal_record_id": subject.get(v["record"]),
                                    "no_of_verifications_required": 0, "no_of_verifications_done": 0,
                                    "deduplication_register_status": "COMPLETED",
                                    "deduplication_change_request_status": "COMPLETED", "approval_status": "APPROVED",
                                    "created_at": v["approved_at"], "created_by": v["approved_by"],
                                    "approved_at": v["approved_at"], "approved_by": v["approved_by"],
                                    "change_request_source": v["source"], "source_partner_id": PARTNER,
                                    "record_name": v.get("record_name") or None},
                            "records": [], "search": []})
                        entry["records"].append(record)
                        entry["search"].append(search_text(register, v["values"]))
                    else:
                        hid = v["history_record_id"]
                    # The history row of a change is dated by when it was made (the portal lists versions by day), as
                    # the registry's own are. The payload, which the Summary draws, keeps the record's own
                    # creation date and user.
                    row = {**v["values"], "created_at": v["approved_at"], "created_by": v["approved_by"]} \
                        if v["version"] == "change" else v["values"]
                    history.append((hid, sec["tab_id"], sec["section_id"], cr, None, v["source"], sec["is_primary"],
                                    subject.get(v["record"]), v["approved_by"], v["approved_at"],
                                    *[_adapt(row.get(c), c in reg.json_columns) for c in cols]))
                    written.append((hid, register, v["record"], household_key, v["version"], v["log_ids"],
                                    v["approved_by"], v["approved_at"], run_id))
            psycopg2.extras.execute_values(cur, f"""
                INSERT INTO {reg.history} (history_record_id, tab_id, section_id, change_request_id, submission_id,
                       change_request_source, is_primary_section, subject_internal_record_id, approved_by, approved_at,
                       {", ".join(cols)}) VALUES %s ON CONFLICT (history_record_id) DO NOTHING""", history)
            psycopg2.extras.execute_values(cur, """
                INSERT INTO migration.history_version (history_record_id, register, internal_record_id, household_key,
                       version, gen1_log_ids, approved_by, approved_at, run_id) VALUES %s
                ON CONFLICT (history_record_id) DO NOTHING""", written)
        if requests:
            have = required_columns(cur, "g2p_register_change_requests")
            sample = next(iter(requests.values()))["row"]
            if have - set(sample):
                raise SetupError("g2p_register_change_requests requires " + ", ".join(sorted(have - set(sample)))
                                 + ", which the migration does not write")
            names = list(sample)
            psycopg2.extras.execute_values(cur, f"""
                INSERT INTO g2p_register_change_requests ({", ".join(names)}) VALUES %s
                ON CONFLICT (change_request_id) DO NOTHING""",
                                           [[e["row"][n] for n in names] for e in requests.values()])
            psycopg2.extras.execute_values(cur, """
                INSERT INTO g2p_register_change_request_payloads (change_request_id, change_payload, search_text)
                VALUES %s ON CONFLICT (change_request_id) DO NOTHING""",
                                           [(cr, _json(e["records"]),
                                             " ".join(t for t in [e["row"]["record_name"], *e["search"]] if t) or None)
                                            for cr, e in requests.items()])
        by_reason = collections.defaultdict(list)
        for line_id, reason in used.items():
            by_reason[reason].append(line_id)
        for reason, ids in by_reason.items():
            cur.execute("UPDATE migration.gen1_change_log_line SET used = %s WHERE gen1_line_id = ANY(%s) "
                        "AND used IS DISTINCT FROM %s", (reason, ids, reason))


# -- which households, and each one's data

def planned_units(dst, src) -> tuple[list, dict, dict]:
    """(units to do, household key -> its progress row, household key -> why it is not done)."""
    progress = {r["household_key"]: r for r in rows(
        dst, "SELECT household_key, status, farmer_ids, fingerprint, fingerprint_version "
             "FROM migration.household_progress")}
    skipped = {k: f"not_loaded ({p['status']})" for k, p in progress.items() if p["status"] != tracking.LOADED}
    farmers = sorted({f for p in progress.values() if p["status"] == tracking.LOADED for f in (p["farmer_ids"] or [])})
    units, _ = source.units(src, farmers)
    src.rollback()
    todo = []
    for u in units:
        if u.key in progress and progress[u.key]["status"] == tracking.LOADED:
            todo.append(u)
    found = {u.key for u in todo}
    for key, p in progress.items():
        if p["status"] == tracking.LOADED and key not in found:
            skipped[key] = "gen1_changed"  # its households are made up differently now: the delta comes first
    return todo, progress, skipped


def reg_ids(src, farmer_ids):
    """g2p_reg_id rows as source.read() has them, with their own id (a change names it)."""
    return rows(src, """SELECT r.id, r.partner_id, t.name AS id_type, r.value, r.status
                          FROM g2p_reg_id r JOIN g2p_id_type t ON t.id = r.id_type
                         WHERE r.partner_id = ANY(%s) ORDER BY r.id""", (farmer_ids,))


def logs_of(dst, data_by_unit: dict) -> tuple[dict, dict]:
    """unit key -> its archived logs, and -> their lines (from migration.gen1_change_log)."""
    owner = {}
    for key, data in data_by_unit.items():
        for model, part in G.PARTS.items():
            for r in data[part]:
                owner[(model, r["id"])] = key
        for h in data["households"]:
            owner[("res.partner", h["id"])] = key
    if not owner:
        return {}, {}
    models, ids = zip(*owner)
    logs = rows(dst, """SELECT l.* FROM migration.gen1_change_log l
                         JOIN unnest(%s::text[], %s::bigint[]) AS r(model, res_id)
                           ON l.model = r.model AND l.res_id = r.res_id""", (list(models), list(ids)))
    lines = rows(dst, "SELECT * FROM migration.gen1_change_log_line WHERE gen1_log_id = ANY(%s)",
                 ([lg["gen1_log_id"] for lg in logs],)) if logs else []
    logs_by, lines_by, unit_of_log = collections.defaultdict(list), collections.defaultdict(list), {}
    for lg in logs:
        key = owner[(lg["model"], lg["res_id"])]
        logs_by[key].append(lg)
        unit_of_log[lg["gen1_log_id"]] = key
    for ln in lines:
        lines_by[unit_of_log[ln["gen1_log_id"]]].append(ln)
    return logs_by, lines_by


def live_rows(dst, regs, gen2_ids) -> dict:
    out = {}
    for reg in regs.values():
        for r in rows(dst, f"SELECT * FROM {reg.live} WHERE internal_record_id = ANY(%s)", (list(gen2_ids),)):
            out[r["internal_record_id"]] = dict(r)
    return out


def apply_versions(dst, src, models, transformer, regs, run_id, log, size=200, keys=None) -> dict:
    """Every household that is in the registry as Gen1 has it, unless it has its history already."""
    todo, progress, skipped = planned_units(dst, src)
    if keys:
        todo = [u for u in todo if u.key in keys]
        skipped = {k: v for k, v in skipped.items() if k in keys}
    look = G.Lookups(src)
    users_ = users(src)
    log_start = one(dst, "SELECT min(changed_at) FROM migration.gen1_change_log")
    counts = collections.Counter()
    for batch in source.batches(todo, size):
        read = source.read_units(src, batch)
        ok = {}
        for unit, data, error in read:
            if error is not None:
                skipped[unit.key] = f"unreadable ({error})"
                continue
            p = progress[unit.key]
            if p["fingerprint_version"] != source.FINGERPRINT_VERSION or p["fingerprint"] != source.fingerprint(data):
                skipped[unit.key] = "gen1_changed"
                continue
            ok[unit.key] = (unit, data)
        if ok:
            every = sorted({f["id"] for _, d in ok.values() for f in d["farmers"]})
            ids = reg_ids(src, every)
            for _, d in ok.values():
                mine = {f["id"] for f in d["farmers"]}
                d["ids"] = [r for r in ids if r["partner_id"] in mine]
        src.rollback()
        gen2 = collections.defaultdict(list)
        for r in rows(dst, "SELECT household_key, gen2_id FROM migration.migrated_record WHERE household_key = ANY(%s)",
                      (list(ok),)):
            gen2[r["household_key"]].append(r["gen2_id"])
        with dst.cursor() as cur:
            edited = tracking.edited(cur, models, [g for k in ok for g in gen2[k]])
        for key in list(ok):
            if edited & set(gen2[key]):
                skipped[key] = "has_gen2_history"
                del ok[key]
        logs_by, lines_by = logs_of(dst, {k: d for k, (_, d) in ok.items()})
        live = live_rows(dst, regs, [g for k in ok for g in gen2[k]])
        for key, (unit, data) in ok.items():
            u = Unit(unit, data, logs_by.get(key, []), lines_by.get(key, []), look)
            mine = {g: live[g] for g in gen2[key] if g in live}
            try:
                out = versions(u, transformer, mine, users_, log_start, regs)
                write(dst, regs, key, out, u.used, run_id)
                dst.commit()
            except Exception as exc:  # one household's history does not stop the others'
                dst.rollback()
                skipped[key] = f"failed ({type(exc).__name__}: {str(exc).strip()[:200]})"
                log.warning("history of %s failed: %s", key, exc)
                continue
            counts["households"] += 1
            for v in out:
                counts[v["version"]] += 1
        log.info("history: %d households done, %d skipped so far", counts["households"], len(skipped))
    counts["skipped"] = len(skipped)
    return {"counts": counts, "skipped": skipped}


# -- checks -----------------------------------------------------------------------------------

def check(dst, regs, audit=None, src=None) -> tuple[list, dict]:
    """(problems, counts). A problem: (part, what, id, detail)."""
    problems, counts = [], {}
    loaded = "(SELECT household_key FROM migration.household_progress WHERE status = 'LOADED')"
    for m, reg in regs.items():
        kinds = [k for k, r in KINDS.items() if r == m]
        # every record of a household that is in has a history (the migration's, or the registry's own)
        for r in rows(dst, f"""
                SELECT m.kind, m.odoo_id, m.gen2_id FROM migration.migrated_record m
                  JOIN {reg.live} live ON live.internal_record_id = m.gen2_id
                 WHERE m.kind = ANY(%s) AND m.household_key IN {loaded}
                   AND NOT EXISTS (SELECT 1 FROM {reg.history} e WHERE e.internal_record_id = m.gen2_id)""",
                      (kinds,)):
            problems.append(("version", m, r["gen2_id"], f"no history ({r['kind']} {r['odoo_id']})"))
        # every row the migration says it wrote is in the history table, for its record
        for r in rows(dst, f"""
                SELECT v.history_record_id FROM migration.history_version v WHERE v.register = %s
                   AND NOT EXISTS (SELECT 1 FROM {reg.history} e WHERE e.history_record_id = v.history_record_id
                                   AND e.internal_record_id = v.internal_record_id)""", (m,)):
            problems.append(("version", m, r["history_record_id"], "history_row_missing"))
        # the newest version is the record, unless the registry has a newer version of its own (the
        # functional id is the registry's: its ID worker may give one after the version is written)
        leave_out = ("last_approved_by", "last_approved_at", "functional_record_id", "created_at", "created_by",
                     *reg.undrawn)
        for r in rows(dst, f"""
                WITH newest AS (
                  SELECT DISTINCT ON (v.internal_record_id) v.internal_record_id, v.history_record_id
                    FROM migration.history_version v WHERE v.register = %s
                   ORDER BY v.internal_record_id, v.approved_at DESC, v.history_record_id DESC)
                SELECT n.internal_record_id FROM newest n
                  JOIN {reg.history} e ON e.history_record_id = n.history_record_id
                  JOIN {reg.live} live ON live.internal_record_id = n.internal_record_id
                 WHERE NOT EXISTS (SELECT 1 FROM {reg.history} o WHERE o.internal_record_id = n.internal_record_id
                                   AND o.approved_at > e.approved_at
                                   AND NOT EXISTS (SELECT 1 FROM migration.history_version x
                                                   WHERE x.history_record_id = o.history_record_id))
                   AND ROW({reg.compare('e', leave_out)}) IS DISTINCT FROM ROW({reg.compare('live', leave_out)})""",
                      (m,)):
            problems.append(("version", m, r["internal_record_id"], "newest_version_is_not_the_record"))
        # every version of a change is a change request of its own, with its values, and in a section on a tab
        for what, where in (
                ("no_change_request", "e.change_request_id IS NULL"),
                ("change_request_missing", "e.change_request_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM "
                 "g2p_register_change_requests c WHERE c.change_request_id = e.change_request_id)"),
                ("change_request_payload_missing", "e.change_request_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM "
                 "g2p_register_change_request_payloads p WHERE p.change_request_id = e.change_request_id)"),
                ("section_not_on_the_tab", "NOT EXISTS (SELECT 1 FROM g2p_register_ui_tab_sections ts "
                 "WHERE ts.tab_id = e.tab_id AND ts.section_id = e.section_id)")):
            for r in rows(dst, f"""
                    SELECT v.history_record_id FROM migration.history_version v
                      JOIN {reg.history} e ON e.history_record_id = v.history_record_id
                     WHERE v.register = %s AND v.version = 'change' AND ({where}) LIMIT 1000""", (m,)):
                problems.append(("version", m, r["history_record_id"], what))
        counts[f"versions {m}"] = one(dst, "SELECT count(*) FROM migration.history_version WHERE register = %s", (m,))
    # every line of a household that is in was made something of
    for r in rows(dst, f"""
            SELECT ln.gen1_line_id FROM migration.gen1_change_log_line ln
              JOIN migration.gen1_change_log lg ON lg.gen1_log_id = ln.gen1_log_id
              JOIN migration.migrated_record m ON m.gen2_id = lg.gen2_id
             WHERE lg.status = 'linked' AND ln.used IS NULL AND m.household_key IN {loaded} LIMIT 1000"""):
        problems.append(("archive", "gen1_change_log_line", r["gen1_line_id"], "not_accounted_for"))
    counts["lines"] = dict((r["used"] or "(none yet)", r["n"]) for r in rows(
        dst, "SELECT used, count(*) AS n FROM migration.gen1_change_log_line GROUP BY 1 ORDER BY 1"))
    if audit is not None:
        for gen1, mine, label in (("g2p_change_log", "gen1_change_log", "changes"),
                                  ("g2p_change_log_line", "gen1_change_log_line", "field lines")):
            a, b = one(audit, f"SELECT count(*) FROM {gen1}"), one(dst, f"SELECT count(*) FROM migration.{mine}")
            counts[mine] = b
            if a != b:
                problems.append(("archive", mine, "", f"Gen1 has {a} {label}, the archive {b}"))
    if src is not None and table_exists(src, "public", "res_partner_change_request"):
        a = one(src, "SELECT count(*) FROM res_partner_change_request")
        b = one(dst, "SELECT count(*) FROM migration.gen1_change_request")
        counts["gen1_change_request"] = b
        if a != b:
            problems.append(("archive", "gen1_change_request", "", f"Gen1 has {a} update requests, the archive {b}"))
    for r in rows(dst, """SELECT gen1_log_id, gen2_id FROM migration.gen1_change_log c WHERE status = 'linked'
                           AND NOT EXISTS (SELECT 1 FROM migration.migrated_record m WHERE m.gen2_id = c.gen2_id)"""):
        problems.append(("archive", "gen1_change_log", r["gen1_log_id"], f"linked to unknown record {r['gen2_id']}"))
    return problems, counts


def evidence(dst, regs, fr_id) -> list[str]:
    farmer = rows(dst, "SELECT internal_record_id FROM g2p_register_farmers WHERE functional_record_id = %s "
                       "OR internal_record_id = %s", (fr_id, fr_id))
    if not farmer:
        raise SetupError(f"{fr_id} is not in the registry's farmers")
    fid = farmer[0]["internal_record_id"]
    odoo = one(dst, "SELECT odoo_id FROM migration.migrated_record WHERE kind = 'farmer' AND gen2_id = %s", (fid,))
    out = [f"History of {fr_id}", f"farmer profile res.partner {odoo}  ->  registry farmer {fid}", "",
           "Registry history (newest first):"]
    ids = {fid}
    for m, reg in regs.items():
        for r in rows(dst, f"""
                SELECT e.history_record_id, e.internal_record_id, e.approved_by, e.approved_at, e.change_request_source,
                       v.version, v.gen1_log_ids
                  FROM {reg.history} e LEFT JOIN migration.history_version v ON v.history_record_id = e.history_record_id
                 WHERE e.internal_record_id = %s OR e.subject_internal_record_id = %s
                 ORDER BY e.approved_at DESC""", (fid, fid)):
            ids.add(r["internal_record_id"])
            out.append(f"  {r['approved_at']}  {m:16} {r['internal_record_id']}  by {r['approved_by']} "
                       f"({r['change_request_source']})  "
                       + (f"migration: {r['version']} {r['gen1_log_ids'] or ''}" if r["version"] else "made in the registry"))
    out += ["", "Farmer profile changes (archive), oldest first:"]
    for r in rows(dst, """SELECT c.gen1_log_id, c.model, c.res_id, c.method, c.user_login, c.changed_at,
                                 l.field_name, l.old_value_text, l.new_value_text, l.used
                            FROM migration.gen1_change_log c
                            LEFT JOIN migration.gen1_change_log_line l ON l.gen1_log_id = c.gen1_log_id
                           WHERE c.gen2_id = ANY(%s) ORDER BY c.changed_at, c.gen1_log_id, l.gen1_line_id""", (list(ids),)):
        out.append(f"  {r['changed_at']}  log {r['gen1_log_id']} {r['model']} {r['res_id']} {r['method']} by "
                   f"{r['user_login']}" + (f"  {r['field_name']}: {r['old_value_text']!s} -> {r['new_value_text']!s}"
                                           f"  [{r['used'] or '-'}]" if r["field_name"] else ""))
    out += ["", "Farmer profile update requests (archive):"]
    for r in rows(dst, """SELECT gen1_request_id, state, request_source, requested_by, validator, requested_at
                            FROM migration.gen1_change_request WHERE gen2_id = %s ORDER BY requested_at""", (fid,)):
        out.append(f"  {r['requested_at']}  request {r['gen1_request_id']}  {r['state']} ({r['request_source']})  "
                   f"by {r['requested_by']}, validated by {r['validator']}")
    return out

