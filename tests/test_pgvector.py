"""pgvector's arithmetic against values recorded on pgvector 0.8.7 (PostgreSQL 17, aarch64): 300 random pairs of
vectors of 1 to 70 dimensions, their four distances, norm, normalisation and sum.

Written as stories (mockkit): Given / When / Then."""
import json
from pathlib import Path

import pytest
from mockkit.story import feature

import postgres_simulator
from postgres_simulator import pgvector

pytestmark = feature("Vector arithmetic")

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


def test_distances_norms_and_sums_match_the_recorded_values(story, cur):
    """Distances, norms and sums of vectors are those of pgvector, to the last digit it shows."""
    story.given(f"{len(PROBE)} pairs of vectors with the seven values pgvector gave for each")
    with story.when("the simulator computes the same values") as computed:
        computed.value = wrong = []
        for p in PROBE:
            a, b = text(p["a"]), text(p["b"])
            cur.execute("select %s::vector <-> %s::vector, %s::vector <#> %s::vector, %s::vector <=> %s::vector, "
                        "%s::vector <+> %s::vector, vector_norm(%s::vector), l2_normalize(%s::vector)::text, "
                        "(%s::vector + %s::vector)::text", (a, b, a, b, a, b, a, b, a, a, a, b))
            got = list(cur.fetchone())
            wrong += [(len(p["a"]), i, got[i], p["r"][i]) for i in range(7) if not same(got[i], p["r"][i])]
    with story.then("none differs"):
        assert not computed.value, f"{len(wrong)} of {7 * len(PROBE)} values differ, first: {wrong[:3]}"


def test_a_wrong_summation_order_is_caught(story):
    """The check above can fail: summing in one float32 lane gives other values for many of the recorded pairs."""
    story.given("the recorded inner products")
    with story.when("they are computed by adding one product after the other") as computed:
        computed.value = 0
        for p in PROBE:
            a = [pgvector.f32(x) for x in p["a"]]
            b = [pgvector.f32(x) for x in p["b"]]
            one_lane = -pgvector.seq_sum(pgvector.f32(x * y) for x, y in zip(a, b))
            computed.value += not same(one_lane, p["r"][1])
    with story.then("more than 50 differ from pgvector"):
        assert computed.value > 50


def test_text_output_of_float4(story):
    """A float4 is written as PostgreSQL writes it."""
    story.given("numbers and how PostgreSQL shows them as float4")
    cases = {1.0: "1", 0.1: "0.1", 123456789.0: "1.2345679e+08", 1e-7: "1e-07", 100000.0: "100000", 1e6: "1e+06",
             123456.7: "123456.7", -0.0: "-0", 0.0001: "0.0001", 1e-6: "1e-06", 3.4e38: "3.4e+38"}
    with story.when("the simulator writes them") as written:
        written.value = {x: pgvector.fmt(pgvector.f32(x)) for x in cases}
    with story.then("each is the same text"):
        assert written.value == cases
