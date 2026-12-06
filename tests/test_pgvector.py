"""pgvector's arithmetic against values recorded on pgvector 0.8.7 (PostgreSQL 17, aarch64): 300 random pairs of
vectors of 1 to 70 dimensions, their four distances, norm, normalisation and sum."""
import json
from pathlib import Path

import pytest

import postgres_simulator

PROBE = json.loads((Path(__file__).resolve().parent / "fixtures" / "pgvector_probe.json").read_text())


def text(values) -> str:
    return "[" + ",".join(str(x) for x in values) + "]"


@pytest.fixture(scope="module")
def cur():
    conn = postgres_simulator.connect(version="17")
    c = conn.cursor()
    c.execute("CREATE EXTENSION vector")
    conn.commit()
    yield c
    conn.close()


def same(a, b) -> bool:
    if isinstance(a, float) and isinstance(b, float):
        return float(f"{a:.12g}") == float(f"{b:.12g}") or (a != a and b != b)
    return a == b


def test_distances_norms_and_sums_match_the_recorded_values(cur):
    wrong = []
    for p in PROBE:
        a, b = text(p["a"]), text(p["b"])
        cur.execute("select %s::vector <-> %s::vector, %s::vector <#> %s::vector, %s::vector <=> %s::vector, "
                    "%s::vector <+> %s::vector, vector_norm(%s::vector), l2_normalize(%s::vector)::text, "
                    "(%s::vector + %s::vector)::text", (a, b, a, b, a, b, a, b, a, a, a, b))
        got = list(cur.fetchone())
        wrong += [(len(p["a"]), i, got[i], p["r"][i]) for i in range(7) if not same(got[i], p["r"][i])]
    assert not wrong, f"{len(wrong)} of {7 * len(PROBE)} values differ, first: {wrong[:3]}"


def test_a_wrong_summation_order_is_caught():
    """The check above can fail: summing in one float32 lane gives other values for many of the recorded pairs."""
    from postgres_simulator import pgvector
    differ = 0
    for p in PROBE:
        a = [pgvector.f32(x) for x in p["a"]]
        b = [pgvector.f32(x) for x in p["b"]]
        one_lane = -pgvector.seq_sum(pgvector.f32(x * y) for x, y in zip(a, b))
        differ += not same(one_lane, p["r"][1])
    assert differ > 50


def test_text_output_of_float4():
    from postgres_simulator.pgvector import f32, fmt
    cases = {1.0: "1", 0.1: "0.1", 123456789.0: "1.2345679e+08", 1e-7: "1e-07", 100000.0: "100000", 1e6: "1e+06",
             123456.7: "123456.7", -0.0: "-0", 0.0001: "0.0001", 1e-6: "1e-06", 3.4e38: "3.4e+38"}
    for x, shown in cases.items():
        assert fmt(f32(x)) == shown
