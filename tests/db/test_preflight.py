"""preflight.py: what a run needs, reached from where it runs. Reads only."""
import subprocess
import sys

from conftest import IDGEN_DSN, ROOT


def preflight(world, *args, **env):
    done = subprocess.run([sys.executable, str(ROOT / "preflight.py"), *args], cwd=ROOT, capture_output=True, text=True,
                          env={**world.env, "AUDIT_DSN": "", "MDS_API_URL": "", "IDGEN_DSN": IDGEN_DSN, **env}, timeout=300)
    lines = [line for line in done.stdout.splitlines() if line.split(" ", 1)[0] in ("OK", "FAILED", "not", "skipped")]
    return done.returncode, {line.split()[-1] if line.startswith("not given") else line.split()[1]: line for line in lines}


def test_everything_given_is_reached(world):
    world.farmers(2)
    assert world.migrate()[0] == 0
    code, found = preflight(world, "--pack-only")
    assert code == 0, found
    assert found["SOURCE_DSN"].startswith("OK") and "database.uuid: gen1-uuid" in found["SOURCE_DSN"]
    assert found["TARGET_DSN"].startswith("OK") and "the migration loaded 2" in found["TARGET_DSN"]
    assert found["IDGEN_DSN"].startswith("OK") and "id_pool_farmer" in found["IDGEN_DSN"]
    assert "AUDIT_DSN" in "".join(found.values())  # not given: only history.py needs it


def test_what_cannot_be_reached_is_said(world):
    bad = world.env["TARGET_DSN"].rsplit("/", 1)[0] + "/no_such_database"
    code, found = preflight(world, "--pack-only", TARGET_DSN=bad, IDGEN_DSN="")
    assert code == 1
    assert found["TARGET_DSN"].startswith("FAILED") and "no_such_database" in found["TARGET_DSN"]
    assert found["SOURCE_DSN"].startswith("OK")


def test_master_data_is_needed_without_pack_only(world):
    code, found = preflight(world)
    assert code == 1 and any(line.startswith("not given") and "MDS_API_URL" in line for line in found.values())
