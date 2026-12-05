"""SQL scenarios: a list of statements run through a DB-API connection on a target; results are recorded and compared.

A scenario: {"name", "service": "postgres" | "mysql", "steps": [{"sql": "...", "params": [...]} | {"commit": true} |
{"rollback": true}]}. Every scenario runs in its own schema (PostgreSQL) or database (MySQL), created and dropped by
the runner, so statements name tables without a schema.
"""
from __future__ import annotations

import datetime
import decimal
import re
import uuid


def plain(v):
    if v is None or isinstance(v, (bool, int, str)):
        return v
    if isinstance(v, float):
        return {"$float": float(f"{v:.12g}")} if v == v and abs(v) != float("inf") else {"$float": str(v)}
    if isinstance(v, decimal.Decimal):
        return {"$dec": str(v)}
    if isinstance(v, datetime.datetime):
        return {"$ts": v.isoformat()}
    if isinstance(v, datetime.date):
        return {"$date": v.isoformat()}
    if isinstance(v, datetime.time):
        return {"$time": v.isoformat()}
    if isinstance(v, datetime.timedelta):
        return {"$interval": v.total_seconds()}
    if isinstance(v, (bytes, bytearray, memoryview)):
        return {"$bytes": bytes(v).hex()}
    if isinstance(v, uuid.UUID):
        return {"$uuid": str(v)}
    if isinstance(v, (list, tuple)):
        return [plain(x) for x in v]
    if isinstance(v, dict):
        return {str(k): plain(x) for k, x in v.items()}
    return {"$other": type(v).__name__ + ":" + str(v)}


def sqlstate(e: Exception):
    if e.args and isinstance(e.args[0], int) and len(e.args) > 1:
        return e.args[0]            # MySQL: the error number says more than its SQLSTATE class
    for attr in ("sqlstate", "pgcode"):
        if getattr(e, attr, None):
            return getattr(e, attr)
    diag = getattr(e, "diag", None)
    if diag is not None and getattr(diag, "sqlstate", None):
        return diag.sqlstate
    if e.args and isinstance(e.args[0], int):
        return e.args[0]            # MySQL: the error number
    return None


def run(scenario: dict, conn) -> dict:
    steps = []
    cur = conn.cursor()
    for st in scenario["steps"]:
        if st.get("commit") or st.get("rollback"):
            try:
                conn.commit() if st.get("commit") else conn.rollback()
                steps.append({"ok": True, "tx": "commit" if st.get("commit") else "rollback"})
            except Exception as e:  # noqa: BLE001
                steps.append({"ok": False, "code": sqlstate(e), "kind": type(e).__name__})
            continue
        try:
            cur.execute(st["sql"], tuple(st["params"]) if st.get("params") else None)
            row = {"ok": True, "rowcount": cur.rowcount}
            if cur.description is not None:
                row["columns"] = [d[0] for d in cur.description]
                rows = [plain(list(r)) for r in cur.fetchall()]
                row["rows"] = rows
            steps.append(row)
        except Exception as e:  # noqa: BLE001  (every driver error is a result)
            steps.append({"ok": False, "code": sqlstate(e), "kind": type(e).__name__, "message": str(e).splitlines()[0][:200]})
    return {"name": scenario["name"], "service": scenario["service"], "steps": steps}


def ordered(sql: str) -> bool:
    return bool(re.search(r"\border\s+by\b", sql, re.I))


def compare(scenario: dict, real: dict, other: dict) -> dict:
    rows = []
    for st, a, b in zip(scenario["steps"], real["steps"], other["steps"]):
        same_outcome = a["ok"] == b["ok"] and (a["ok"] or a.get("code") == b.get("code"))
        same = same_outcome
        if same and a["ok"] and "rows" in a:
            ra, rb = a["rows"], b.get("rows")
            if rb is None:
                same = False
            else:
                if not ordered(st.get("sql", "")):
                    key = lambda r: repr(r)  # noqa: E731
                    ra, rb = sorted(ra, key=key), sorted(rb, key=key)
                same = ra == rb and [c.lower() for c in a["columns"]] == [c.lower() for c in b.get("columns", [])]
        elif same and a["ok"] and "tx" not in a:
            dml = re.match(r"\s*(insert|update|delete|merge)\b", st.get("sql", ""), re.I)
            same = (a.get("rowcount") == b.get("rowcount")) if dml else "rows" not in b
        rows.append({"outcome": same_outcome, "values": same})
    return {"name": real["name"], "steps": rows, "agrees": all(r["values"] for r in rows)}
