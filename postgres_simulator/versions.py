"""What differs between PostgreSQL 15, 16 and 17, in one place. Every rule here was recorded on the three servers
(scenarios/postgres/versions_0_3.json in the lab): a statement that uses something a version does not have fails as
that version fails, before the statement is run."""
import re

from . import errors

VERSIONS = (15, 16, 17)
_QUOTED = re.compile(r"""('(?:[^']|'')*'|"(?:[^"]|"")*")""")


def outside(text: str) -> str:
    """The statement with quoted strings and names blanked, so rules match only SQL words."""
    return _QUOTED.sub(lambda m: m.group(0)[0] + " " * (len(m.group(0)) - 2) + m.group(0)[-1], text)


def _missing(name: str):
    return errors.UndefinedFunction(f"function {name} does not exist")


def _syntax(near: str):
    return errors.SyntaxError(f'syntax error at or near "{near}"')


# (pattern on the SQL words, first version that has it, error of the versions before)
ADDED = [
    (r"\bIS\s+(NOT\s+)?JSON\b", 16, lambda m: _syntax("JSON")),
    (r"\bJSON_ARRAY\s*\(\s*(SELECT|WITH|VALUES)\b", 16, lambda m: _syntax(m.group(1))),
    (r"\bJSON_OBJECT(AGG)?\s*\([^)]*:", 16, lambda m: _syntax(":")),
    (r"\bJSON_ARRAY(AGG)?\s*\([^)]*\b(NULL|ABSENT)\s+ON\s+NULL\b", 16, lambda m: _syntax("NULL")),
    (r"\b(JSON_ARRAY|JSON_ARRAYAGG|ANY_VALUE|PG_INPUT_IS_VALID|PG_INPUT_ERROR_INFO|ERFC?|ARRAY_SHUFFLE|ARRAY_SAMPLE|"
     r"RANDOM_NORMAL|DATE_ADD|DATE_SUBTRACT)\s*\(", 16, lambda m: _missing(m.group(1).lower())),
    (r"\bSYSTEM_USER\b", 16, lambda m: errors.UndefinedColumn('column "system_user" does not exist')),
    (r"\bMERGE\b[^;]*\bWHEN\s+NOT\s+MATCHED\s+BY\b", 17, lambda m: _syntax("BY")),

    (r"\bJSON_(VALUE|QUERY|EXISTS)\s*\([^;]*\bRETURNING\b", 17, lambda m: _syntax("RETURNING")),
    (r"\bJSON_TABLE\s*\(", 17, lambda m: _syntax("COLUMNS")),
    (r"\b(JSON_VALUE|JSON_QUERY|JSON_EXISTS|JSON_SCALAR|JSON_SERIALIZE|TO_BIN|TO_OCT|UUID_EXTRACT_VERSION|"
     r"UUID_EXTRACT_TIMESTAMP|UNICODE_VERSION|MERGE_ACTION)\s*\(", 17, lambda m: _missing(m.group(1).lower())),
    (r"\bALTER\s+COLUMN\s+\w+\s+SET\s+EXPRESSION\b", 17, lambda m: _syntax("EXPRESSION")),
]

# settings: name -> (first version that has it, last version that has it)
SETTINGS = {"lc_collate": (15, 15), "lc_ctype": (15, 15), "force_parallel_mode": (15, 15),
            "debug_parallel_query": (16, 99), "old_snapshot_threshold": (15, 16), "transaction_timeout": (17, 99)}
RELEASES = {15: "15.20", 16: "16.16", 17: "17.12"}          # the minor releases the recordings were made on
SETTING_VALUES = {"lc_collate": "en_US.utf8", "lc_ctype": "en_US.utf8", "force_parallel_mode": "off",
                  "debug_parallel_query": "off", "old_snapshot_threshold": "-1", "transaction_timeout": "0"}

def arguments(words: str, start: int) -> int:
    """How many arguments the call whose "(" is at `start` has."""
    depth, count, empty = 0, 1, True
    for ch in words[start:]:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return 0 if empty else count
        elif ch == "," and depth == 1:
            count += 1
        elif not ch.isspace() and depth >= 1:
            empty = False
    return count


def gate(text: str, version: int, missing=None):
    """Raise the error the chosen version gives for something it does not have: a syntax error first (the parser
    runs before functions are looked up), then an unknown function (`missing`, found by the SQL/JSON gate)."""
    words = outside(text)
    if version < 16:
        for m in re.finditer(r"\bgenerate_series\s*\(", words, re.I):
            if arguments(words, m.end() - 1) == 4 and missing is None:   # a missing function: after 25P02
                missing = errors.UndefinedFunction("function generate_series(timestamp with time zone, timestamp "
                                                   "with time zone, interval, unknown) does not exist")
    found = []
    if version < 17 and re.match(r"\s*(WITH\b.*?\(\s*)?MERGE\b", words, re.I | re.S):
        depth = 0                                   # RETURNING of the MERGE itself, not one inside a call
        start = re.search(r"\bMERGE\b", words, re.I).start()
        for m in re.finditer(r"[()]|\bRETURNING\b", words[start:], re.I):
            if m.group(0) == "(":
                depth += 1
            elif m.group(0) == ")":
                depth -= 1
            elif depth <= (1 if re.match(r"\s*WITH\b", words, re.I) else 0) and depth >= 0:
                found.append(_syntax("RETURNING"))
                break
    for pattern, first, error in ADDED:
        if version < first:
            m = re.search(pattern, words, re.I | re.S)
            if m:
                found.append(error(m))
    if missing is not None:
        found.append(missing)
    for e in found:
        if isinstance(e, errors.SyntaxError):
            raise e
    return found[0] if found else None          # raised by the caller after the parser's own checks


def gate_tree(tree, version: int):
    """Rules that need the parsed statement: how many arguments a function takes in each version."""
    from sqlglot import exp
    for node in tree.find_all(exp.Rand):
        if node.args.get("lower") is not None and version < 17:
            raise errors.UndefinedFunction("function random(integer, integer) does not exist")
    for node in tree.find_all(exp.Anonymous, exp.GenerateSeries):
        name = node.name.lower() if isinstance(node, exp.Anonymous) else "generate_series"
        count = len(node.expressions) if isinstance(node, exp.Anonymous) else sum(
            1 for k in ("start", "end", "step") if node.args.get(k) is not None)
        if name == "generate_series" and count == 4 and version < 16:
            raise errors.UndefinedFunction("function generate_series(timestamp with time zone, timestamp with time "
                                           "zone, interval, unknown) does not exist")
    for lit in tree.find_all(exp.Cast):
        if lit.to.is_type("interval") and isinstance(lit.this, exp.Literal) and lit.this.is_string:
            value = lit.this.name.strip().lower()
            if value in ("infinity", "-infinity", "+infinity") and version < 17:
                raise errors.InvalidDatetimeFormat(f'invalid input syntax for type interval: "{lit.this.name}"')
            if version >= 17 and re.search(r"\bago\b", value) and not re.search(r"\bago\s*$", value):
                raise errors.InvalidDatetimeFormat(f'invalid input syntax for type interval: "{lit.this.name}"')


def literals(text: str, version: int) -> str:
    """16 reads 0x1F, 0o17, 0b101 and 1_000 as numbers; 15 refuses them as trailing junk."""
    out, pos = [], 0
    words = outside(text)
    for m in re.finditer(r"(?<![\w$.'\"])(\d[\w.]*)", words):
        token = m.group(1)
        if not re.search(r"[xXoObB_]", token) or re.fullmatch(r"\d+(\.\d*)?([eE][+-]?\d+)?", token):
            continue
        if re.fullmatch(r"\d+(\.\d*)?[eE]", token):
            continue
        base = {"x": 16, "o": 8, "b": 2}.get(token[1:2].lower()) if token.startswith("0") and len(token) > 1 else None
        body = token[2:] if base else token
        if version < 16:
            raise errors.SyntaxError(f'trailing junk after numeric literal at or near "{token}"')
        if base:
            digits = body.replace("_", "")
            if not digits or body.startswith("__") or body.endswith("_") or "__" in body:
                raise errors.SyntaxError(f'invalid {dict([(16, "hexadecimal"), (8, "octal"), (2, "binary")])[base]} '
                                         f'integer at or near "{token}"')
            try:
                value = str(int(digits, base))
                if int(value) >= 2 ** 63:                  # beyond bigint the literal is numeric
                    value = f"CAST('{value}' AS NUMERIC)"
            except ValueError:
                raise errors.SyntaxError(f'trailing junk after numeric literal at or near "{token}"') from None
        else:
            if "__" in token or token.endswith("_") or "_." in token or "._" in token or \
                    not re.fullmatch(r"[\d_]+(\.[\d_]*)?([eE][+-]?\d+)?", token):
                raise errors.SyntaxError(f'trailing junk after numeric literal at or near "{token}"')
            value = token.replace("_", "")
        out.append(text[pos:m.start(1)] + value)
        pos = m.end(1)
    return "".join(out) + text[pos:]


def text_to_int(value: str, version: int):
    """'0x10'::int and '1_000'::int are numbers from 16 on; None when the text is not such a number."""
    if version < 16:
        return None
    s = value.strip()
    sign = -1 if s.startswith("-") else 1
    s = s.lstrip("+-")
    base = {"0x": 16, "0o": 8, "0b": 2}.get(s[:2].lower())
    body = s[2:] if base else s
    if not body or body.startswith("_") or body.endswith("_") or "__" in body:
        return None
    try:
        return sign * int(body.replace("_", ""), base or 10)
    except ValueError:
        return None


def show(name: str, version: int) -> str:
    """SHOW of a setting that changed between versions, or of the server version."""
    name = name.lower()
    if name == "server_version":
        return RELEASES[version]
    if name == "server_version_num":
        major, minor = RELEASES[version].split(".")
        return str(int(major) * 10000 + int(minor))
    first, last = SETTINGS.get(name, (0, 0))
    if first <= version <= last:
        return SETTING_VALUES[name]
    if name in SETTINGS:
        raise errors.Error(f'unrecognized configuration parameter "{name}"', "42704")
    raise errors.NotSimulated(f'SHOW {name} is not simulated')


def explain(text: str, version: int):
    """EXPLAIN: the option checks of each version; the plan itself is not simulated."""
    m = re.match(r"(?is)\s*EXPLAIN\s*\(([^)]*)\)\s*(.*)", text)
    options = [o.strip().split()[0].lower() for o in m.group(1).split(",") if o.strip()] if m else []
    query = m.group(2) if m else re.sub(r"(?is)^\s*EXPLAIN(\s+ANALY[SZ]E)?(\s+VERBOSE)?", "", text)
    known = {"analyze", "verbose", "costs", "settings", "buffers", "wal", "timing", "summary", "format"}
    known |= {"generic_plan"} if version >= 16 else set()
    known |= {"memory", "serialize"} if version >= 17 else set()
    if "generic_plan" not in options or version < 16:
        p = re.search(r"\$(\d+)", outside(query))
        if p:
            raise errors.Error(f"there is no parameter ${p.group(1)}", "42P02")
    for o in options:
        if o not in known:
            raise errors.SyntaxError(f'unrecognized EXPLAIN option "{o}"')
    if "serialize" in options and "analyze" not in options:
        raise errors.Error("EXPLAIN option SERIALIZE requires ANALYZE", "22023")
    if "generic_plan" in options and "analyze" in options:
        raise errors.Error("EXPLAIN options ANALYZE and GENERIC_PLAN cannot be used together", "22023")
    raise errors.NotSimulated("the plan of EXPLAIN is not simulated")


def iso(text) -> str:
    """An ISO time or timestamp with six fraction digits: Python 3.10 reads three or six only ('15:30:45.25' fails)."""
    return re.sub(r"\.(\d{1,6})\d*", lambda m: "." + m.group(1).ljust(6, "0"), str(text), count=1)
