import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import sqllab  # noqa: E402

import postgres_simulator  # noqa: E402

FIX = HERE / "fixtures"


def scenario_files() -> list:
    return sorted(p.name for p in (FIX / "real").glob("*.json"))


def replay(scenario: dict) -> dict:
    """Run one scenario on a fresh simulated connection and return its recording."""
    conn = postgres_simulator.connect()
    try:
        return json.loads(json.dumps(sqllab.run(scenario, conn)))
    finally:
        conn.close()


def load(kind: str, name: str) -> list:
    return json.loads((FIX / kind / name).read_text())
