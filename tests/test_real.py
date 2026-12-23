"""Every scenario is replayed on the simulator of each version and compared with what a real PostgreSQL 15, 16 and 17
server answered.

Written as stories (mockkit): Given / When / Then."""
import copy
import re
import sys

import pytest
import sqllab
from conftest import load, replay, scenario_files
from mockkit.story import feature

pytestmark = feature("Agreement with real PostgreSQL")

# share of scenarios that must agree, per recording file (measured; raise when a fix raises it)
FLOORS = {"base.json": 1.0, "gemini_r1.json": 0.97, "features_0_2.json": 1.0, "jsonb_0_2.json": 0.66, "catalog_0_2.json": 1.0,
          "gemini_r2a.json": 1.0, "gemini_r2b.json": 0.87,
          # 0.6.0: foreign keys by ALTER TABLE, LATERAL, bytea, long numerics; the second file was written after the
          # code and scored 10 of 15 the first time, 12 of 15 after the fixes
          "features_0_6.json": 1.0, "features_0_6_held.json": 0.8,
          # entries that docs/limits.md listed although they work
          "limits_closed.json": 1.0,
          # the held-out file of 0.1.0 was corrected for 0.2.0; the one of 0.2.0 was scored once with the engine frozen:
          # its misses are listed in docs/limits.md, not fixed
          "holdout_a.json": 0.92, "holdout_b.json": 1.0,
          # pgvector (0.4.0): the base file and Gemini round 1, recorded with pgvector 0.8.7
          "pgvector_base.json": 1.0, "pgvector_gemini_r1a.json": 1.0, "pgvector_gemini_r1b.json": 1.0,
          "pgvector_gemini_r2a.json": 1.0, "pgvector_gemini_r2b.json": 1.0,
          # the pgvector held-out file, scored once with the engine frozen (4b2ea12): 27/39 on 15, 16 and 17; fixed
          # after the fixes: 39/39
          "pgvector_holdout_h1.json": 1.0}
# the file of what differs between the versions (0.3.0): the plan text of EXPLAIN and two system catalog queries are
# not simulated (docs/limits.md)
VERSION_FLOORS = {("15", "holdout_r5.json"): 0.93, ("16", "holdout_r5.json"): 0.86, ("17", "holdout_r5.json"): 0.8,
                  # holdout_r5: Gemini's held-out file for 0.5.0, scored once on the frozen 0.5.0 (19, 12, 6 of 30)
                  ("15", "features_0_5.json"): 1.0, ("16", "features_0_5.json"): 1.0, ("17", "features_0_5.json"): 1.0,
                  ("15", "versions_0_3.json"): 0.95, ("16", "versions_0_3.json"): 0.9, ("17", "versions_0_3.json"): 0.9,
                  # Gemini round 1 of 0.3.0 (SQL/JSON and writes across versions): bytea and numerics beyond 2^63 are
                  # not simulated
                  ("15", "p4_pg_r1a.json"): 1.0, ("16", "p4_pg_r1a.json"): 0.97, ("17", "p4_pg_r1a.json"): 0.97,
                  ("15", "p4_pg_r1b.json"): 1.0, ("16", "p4_pg_r1b.json"): 1.0, ("17", "p4_pg_r1b.json"): 1.0,
                  ("15", "p4_pg_r2a.json"): 1.0, ("16", "p4_pg_r2a.json"): 1.0, ("17", "p4_pg_r2a.json"): 1.0,
                  # round 2b: an interval's unit (days or hours) across a DST change, the scale of each value of an
                  # unconstrained numeric, and the place of '-infinity'::interval in one sort are not simulated
                  ("15", "p4_pg_r2b.json"): 1.0, ("16", "p4_pg_r2b.json"): 0.975, ("17", "p4_pg_r2b.json"): 0.95,
                  # the held-out file of 0.3.0, scored once with the engine frozen (82856cf): 30/26/28 of 36, misses in
                  # docs/limits.md; fixed after the release (floors at the measured values since)
                  ("15", "p4_pg_h1.json"): 1.0, ("16", "p4_pg_h1.json"): 0.97, ("17", "p4_pg_h1.json"): 0.94}


@pytest.mark.parametrize("version,name", scenario_files())
def test_scenarios_agree_with_the_real_server(story, version, name):
    """The simulator answers the recorded statements as the real server did."""
    story.given(f"the scenarios of {name}, as PostgreSQL {version} answered them")
    real = load(f"real@{version}", name)
    scenarios = {s["name"]: s for s in load("scenarios", name)}
    floor = VERSION_FLOORS.get((version, name), FLOORS.get(name, 0.0))
    if name == "pgvector_holdout_h1.json" and sys.version_info < (3, 11):
        floor -= 1 / 39 + 0.001  # avg(vector) OVER (...) needs SQLite window functions from Python 3.11 (limits.md)
    with story.when("each scenario is replayed on a fresh simulator") as rows:
        rows.value = [sqllab.compare(scenarios[r["name"]], r, replay(scenarios[r["name"]], version)) for r in real]
    with story.then(f"at least {floor:.0%} of the scenarios agree, in every row, count and error code"):
        failing = [r["name"] for r in rows.value if not r["agrees"]]
        assert 1 - len(failing) / len(rows.value) >= floor, \
            f"PostgreSQL {version}: {len(failing)} of {len(rows.value)} scenarios differ from the real server: {failing[:8]}"
    share = 0.78 if name.startswith("holdout") else 0.9
    with story.then(f"at least {share:.0%} of the statements succeed or fail as on the server"):
        steps = [s for r in rows.value for s in r["steps"]]
        assert sum(s["outcome"] for s in steps) / len(steps) >= share


def changed(scenario, recording):
    """Copies of a recording, each with one value, row count or error code changed."""
    for i, step in enumerate(recording["steps"]):
        other = copy.deepcopy(recording)
        target = other["steps"][i]
        if not target["ok"]:
            target["code"] = "00000"
        elif target.get("rows"):
            target["rows"][0][0] = "changed"
        elif "tx" not in target and "rows" not in target and re.match(r"\s*(insert|update|delete)",
                                                                      scenario["steps"][i].get("sql", ""), re.I):
            target["rowcount"] = 999
        else:
            continue
        yield other


def test_the_comparison_can_fail(story):
    """The comparison is no rubber stamp: one changed value, row count or error code is reported."""
    story.given("the base recordings of PostgreSQL 16")
    scenarios = {s["name"]: s for s in load("scenarios", "base.json")}
    with story.when("each is compared with copies that have one answer changed") as noticed:
        noticed.value = [not sqllab.compare(scenarios[r["name"]], r, other)["agrees"]
                         for r in load("real@16", "base.json") for other in changed(scenarios[r["name"]], r)]
    with story.then("every one of more than 80 changes is noticed"):
        assert len(noticed.value) > 80 and all(noticed.value)
