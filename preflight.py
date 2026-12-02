"""Before a run: can the migration reach everything it needs, from where it runs? Reads only.

  python preflight.py              every setting: the four databases and Master Data
  python preflight.py --pack-only  the same, without Master Data (local tests only)

For each it connects and reads a little, and prints OK or what went wrong:

  SOURCE_DSN   farmer profile (Gen1): its farmers, and its database.uuid
  AUDIT_DSN    farmer profile's audit database: its change log (history.py only)
  TARGET_DSN   the registry (Gen2): its farmers, and whether the migration has been run on it
  IDGEN_DSN    Gen2's ID generator: the pool of farmer numbers
  MDS_*        the Master Data Service, signed in as the registry: its code lists and locations

A setting that is not given is reported as such: AUDIT_DSN is needed only for history.py, IDGEN_DSN
only when a farmer has a Farmer ID. Exit code 0 when everything given was reached, 1 otherwise.
Nothing is written anywhere.
"""
import argparse
import logging
import os
import sys

import psycopg2
from sqlalchemy import create_engine, text

from migrate import init_registry

OK, FAILED, NOT_GIVEN = "OK", "FAILED", "not given"


def _read(dsn_name, queries):
    """Connect read-only with the libpq DSN in dsn_name and run these (label, sql): one value each."""
    conn = psycopg2.connect(os.environ[dsn_name], connect_timeout=10)
    try:
        conn.set_session(readonly=True)
        out = []
        with conn.cursor() as cur:
            for label, sql in queries:
                cur.execute(sql)
                out.append(f"{label} {cur.fetchone()[0]}")
        return "; ".join(out)
    finally:
        conn.close()


def source():
    return _read("SOURCE_DSN", [
        ("people:", "SELECT count(*) FROM res_partner WHERE NOT is_group"),
        ("database.uuid:", "SELECT coalesce((SELECT value FROM ir_config_parameter WHERE key = 'database.uuid'), '(none)')")])


def audit():
    return _read("AUDIT_DSN", [("changes logged:", "SELECT count(*) FROM g2p_change_log")])


def idgen():
    from farmer_profile import farmer_ids
    pool = farmer_ids.pool_connection()  # checks the table is there
    try:
        with pool.cursor() as cur:
            cur.execute(f"SELECT count(*) FILTER (WHERE status = 'AVAILABLE'), count(*) FILTER (WHERE status = 'TAKEN') "
                        f"FROM {farmer_ids.POOL}")
            available, taken = cur.fetchone()
        return f"{farmer_ids.POOL}: {available} AVAILABLE, {taken} TAKEN"
    finally:
        pool.close()


def target():
    import importlib
    models = importlib.import_module("openg2p_registry_extensions.register_domain.models")
    engine = create_engine(os.environ["TARGET_DSN"], connect_args={"connect_timeout": 10})
    try:
        with engine.connect() as conn:
            farmers = conn.execute(text(f"SELECT count(*) FROM {models.G2PRegisterFarmer.__tablename__}")).scalar()
            migrated = conn.execute(text("SELECT to_regclass('migration.migrated_record') IS NOT NULL")).scalar()
            if migrated:
                ours = conn.execute(text("SELECT count(*) FROM migration.migrated_record WHERE kind = 'farmer'")).scalar()
                return f"farmers: {farmers}, of which the migration loaded {ours}"
            return f"farmers: {farmers}; the migration has not been run on it yet"
    finally:
        engine.dispose()


def master_data(pack_only):
    if pack_only:
        return None
    from farmer_profile.masterdata import MasterData
    return MasterData.from_service().describe()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--pack-only", action="store_true", help="leave Master Data out (local tests only)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    init_registry()
    checks = [("SOURCE_DSN", "farmer profile (Gen1)", source),
              ("AUDIT_DSN", "farmer profile's audit database", audit),
              ("TARGET_DSN", "the registry (Gen2)", target),
              ("IDGEN_DSN", "Gen2's ID generator", idgen),
              ("MDS_API_URL", "the Master Data Service", lambda: master_data(args.pack_only))]
    failed = False
    for setting, what, check in checks:
        if not os.environ.get(setting, "").strip():
            print(f"{NOT_GIVEN:9} {setting:12} {what}")
            failed = failed or setting in ("SOURCE_DSN", "TARGET_DSN") or (setting == "MDS_API_URL" and not args.pack_only)
            continue
        try:
            found = check()
        except BaseException as exc:  # SystemExit too: Master Data refuses with one
            failed = True
            reason = " ".join(str(exc).split()) or type(exc).__name__
            print(f"{FAILED:9} {setting:12} {what}: {reason}")
            continue
        if found is None:
            print(f"{'skipped':9} {setting:12} {what}: --pack-only")
        else:
            print(f"{OK:9} {setting:12} {what}: {found}")
    print("everything given was reached" if not failed else "not everything was reached: see FAILED and 'not given' above")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
