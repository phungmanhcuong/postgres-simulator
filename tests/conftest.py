import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import sqllab  # noqa: E402

import postgres_simulator  # noqa: E402

FIX = HERE / "fixtures"


VERSIONS = ("15", "16", "17")


def scenario_files() -> list:
    """(version, file) for every recording: each file was run on a real PostgreSQL 15, 16 and 17."""
    return [(v, p.name) for v in VERSIONS for p in sorted((FIX / f"real@{v}").glob("*.json"))]


def replay(scenario: dict, version: str = "17") -> dict:
    """Run one scenario on a fresh simulated connection of that version and return its recording."""
    conn = postgres_simulator.connect(version=version)
    if scenario.get("service") == "pgvector":     # recorded with the extension installed before the scenario
        conn.cursor().execute("CREATE EXTENSION IF NOT EXISTS vector")
        conn.commit()
    try:
        return json.loads(json.dumps(sqllab.run(scenario, conn)))
    finally:
        conn.close()


def load(kind: str, name: str) -> list:
    return json.loads((FIX / kind / name).read_text())

# pyproject addopts switch the pytest11 entry point off here (so coverage sees the package imported), so the
# fixtures are loaded below; PLUGIN_INSTALLED tells test_docs whether a plain pytest run gets them
import importlib.metadata as _md  # noqa: E402

PLUGIN_INSTALLED = any(ep.value == "postgres_simulator.pytest_plugin" for ep in _md.entry_points(group="pytest11"))
pytest_plugins = ["postgres_simulator.pytest_plugin"]
