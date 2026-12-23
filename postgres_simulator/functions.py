"""PostgreSQL functions and operators that SQLite lacks or answers differently, as Python functions for SQLite."""
from __future__ import annotations

import datetime
import decimal
import json
import re
import sqlite3
from decimal import Decimal

from . import binary, errors, jsonb, modern, numerics, versions

HALF_UP = decimal.ROUND_HALF_UP


class Raised(Exception):
    """Carries a PostgreSQL error out of a SQLite function call (SQLite itself only reports that one failed)."""


def _date(v) -> datetime.date:
    return datetime.date.fromisoformat(str(v)[:10])


def _stamp(v) -> datetime.datetime:
    text = str(v).replace("T", " ")
    if len(text) <= 10:
        return datetime.datetime.combine(datetime.date.fromisoformat(text), datetime.time())
    return datetime.datetime.fromisoformat(versions.iso(text[:26]))


def _text(dt: datetime.datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S") + (f".{dt.microsecond:06d}".rstrip("0") if dt.microsecond else "")


def ordered_values(rows: list, spec: str) -> list:
    """rows of (value, key, key, ...) in the order that the aggregate's ORDER BY asks for; '!' asks for DISTINCT."""
    distinct, spec = spec.startswith("!"), spec.lstrip("!")
    if distinct:
        seen, kept = set(), []
        for r in rows:
            if r[0] not in seen:
                seen.add(r[0])
                kept.append(r)
        rows = kept
    for i in range(len(spec) - 1, -1, -1):                # a stable sort per key, the last key first
        way = spec[i]
        desc, nulls_first = way in "Dd", way in "DA"
        present = sorted((r for r in rows if r[i + 1] is not None), key=lambda r: r[i + 1], reverse=desc)
        missing = [r for r in rows if r[i + 1] is None]
        rows = missing + present if nulls_first else present + missing
    return [r[0] for r in rows]


def install_ordered(db):
    class StringAgg:
        def __init__(self):
            self.rows, self.sep, self.spec = [], ",", ""

        def step(self, value, sep, spec="", *keys):
            self.sep, self.spec = sep, spec or ""
            if value is not None:
                self.rows.append((str(value),) + keys)

        def finalize(self):
            if not self.rows:
                return None
            return (self.sep or "").join(ordered_values(self.rows, self.spec))

    class ArrayAgg:
        def __init__(self):
            self.rows, self.spec = [], ""

        def step(self, value, spec="", *keys):
            self.spec = spec or ""
            self.rows.append((value,) + keys)

        def finalize(self):
            return json.dumps(ordered_values(self.rows, self.spec)) if self.rows else None

    db.create_aggregate("pg_string_agg", -1, StringAgg)
    db.create_aggregate("pg_array_agg", -1, ArrayAgg)



DATE_TOKENS = ["YYYY", "YY", "MONTH", "Month", "month", "MON", "Mon", "mon", "MM", "DAY", "Day", "day", "DY", "Dy", "dy",
               "DDD", "DD", "ID", "D", "HH24", "HH12", "HH", "MI", "SS", "MS", "US", "AM", "PM", "am", "pm", "TZ", "OF", "Q"]


def to_char(v, fmt, kind):
    """PostgreSQL's to_char for dates, timestamps and numbers: the patterns application code uses."""
    if v is None or fmt is None:
        return None
    if isinstance(v, (int, float)) and kind not in ("date", "timestamp", "timestamptz"):
        return number_to_char(v, str(fmt))
    dt, zoned = _stamp(v), kind == "timestamptz"
    out, i, fm, fmt = [], 0, False, str(fmt)
    while i < len(fmt):
        if fmt.startswith("FM", i):
            fm, i = True, i + 2
            continue
        if fmt[i] == '"':
            end = fmt.find('"', i + 1)
            end = len(fmt) if end < 0 else end
            out.append(fmt[i + 1:end])
            i = end + 1
            continue
        token = next((k for k in DATE_TOKENS if fmt.startswith(k, i)), None)
        if token is None:
            out.append(fmt[i])
            i += 1
            continue
        low = token.lower()
        name = None
        if low in ("month", "mon", "day", "dy"):
            name = dt.strftime({"month": "%B", "mon": "%b", "day": "%A", "dy": "%a"}[low])
            name = name.upper() if token.isupper() else name.lower() if token.islower() else name
            if low in ("month", "day") and not fm:
                name = name.ljust(9)
        number = {"yyyy": (dt.year, 4), "yy": (dt.year % 100, 2), "mm": (dt.month, 2), "ddd": (dt.timetuple().tm_yday, 3),
                  "dd": (dt.day, 2), "id": (dt.isoweekday(), 1), "d": (dt.isoweekday() % 7 + 1, 1), "hh24": (dt.hour, 2),
                  "hh12": ((dt.hour + 11) % 12 + 1, 2), "hh": ((dt.hour + 11) % 12 + 1, 2), "mi": (dt.minute, 2),
                  "ss": (dt.second, 2), "ms": (dt.microsecond // 1000, 3), "us": (dt.microsecond, 6),
                  "q": ((dt.month - 1) // 3 + 1, 1)}.get(low)
        if name is not None:
            out.append(name)
        elif number is not None:
            out.append(str(number[0]) if fm else str(number[0]).zfill(number[1]))
        elif low in ("am", "pm"):
            word = "AM" if dt.hour < 12 else "PM"
            out.append(word if token.isupper() else word.lower())
        elif token == "TZ":
            out.append("UTC" if zoned else "")
        elif token == "OF":
            out.append("+00" if zoned else "")
        fm, i = False, i + len(token)
    return "".join(out)


def number_to_char(v, fmt: str) -> str:
    fm = fmt.startswith("FM")
    body = fmt[2:] if fm else fmt
    signed, angle = body.startswith("S"), body.endswith("PR")
    body = body[1:] if signed else body
    body = body[:-2] if angle else body
    whole, _, frac = body.partition(".")
    places = sum(c in "90" for c in frac)
    d = Decimal(format(v, ".15g") if isinstance(v, float) else str(v)).quantize(Decimal(1).scaleb(-places), rounding=HALF_UP)
    negative, digits = d < 0, format(abs(d), "f")
    int_digits, _, frac_digits = digits.partition(".")
    slots = [c for c in whole if c in "90"]
    if len(int_digits) > len(slots) and int_digits != "0":
        return "#" * (len(body) + 1)
    if int_digits != "0":
        int_digits = int_digits.rjust(len(slots), " ")
    else:                                                 # a zero before the point shows only where the pattern has a 0
        int_digits = (" " * (len(slots) - 1) + ("0" if "0" in whole or not places else " ")) if slots else ""
    text, at, started = [], 0, False
    for c in whole:
        if c in "90":
            ch = int_digits[at]
            at += 1
            if ch == " " or (ch == "0" and not started and at < len(slots) and c == "9" and "0" not in whole[:whole.index(c) + 1]):
                zero = c == "0" or started or "0" in "".join(x for x in whole[:len(text)] if x in "90")
                text.append("0" if zero else " ")
                started = started or zero
            else:
                started = True
                text.append(ch)
        elif c == ",":
            text.append("," if started else " ")
        else:
            text.append(c)
    head = "".join(text)
    lead = len(head) - len(head.lstrip(" "))
    number = head[lead:]
    if number == "" and not places:
        number, lead = "0", max(lead - 1, 0)
    tail = ""
    if "." in body:
        shown = frac_digits.ljust(places, "0")
        if fm:
            keep = max((i + 1 for i, c in enumerate(frac) if c == "0"), default=0)
            while len(shown) > keep and shown.endswith("0"):
                shown = shown[:-1]
        tail = "." + shown
    if angle:
        text = (" " * lead) + ("<" if negative else " ") + number + tail + (">" if negative else " ")
    else:
        sign = ("-" if negative else "+") if signed else ("-" if negative else " ")
        text = (" " * lead) + sign + number + tail
    return text.strip(" ") if fm else text


def install(db, fail, version=17):
    """Register the functions on a SQLite connection. `fail(exc)` remembers a PostgreSQL error and raises."""
    def fn(name, n, f, deterministic=True):
        def wrapped(*args):
            try:
                return f(*args)
            except errors.Error as e:
                fail(e)
            except (ValueError, TypeError, ArithmeticError) as e:
                fail(errors.DataError(str(e), "22000"))
        db.create_function(name, n, wrapped, deterministic=deterministic)

    binary.install(fn)
    numerics.install(db, fn)

    def div(a, b, kind):
        if a is None or b is None:
            return None
        if b == 0:
            raise errors.DivisionByZero("division by zero")
        if kind == "int":
            q = abs(int(a)) // abs(int(b))
            return q if (a >= 0) == (b >= 0) else -q
        if kind == "float":
            return float(a) / float(b)
        return float(Decimal(str(a)) / Decimal(str(b)))

    def mod(a, b):
        if a is None or b is None:
            return None
        if b == 0:
            raise errors.DivisionByZero("division by zero")
        r = abs(a) % abs(b)
        return r if a >= 0 else -r

    def to_int(v, bits=31):
        if v is None:
            return None
        if isinstance(v, (int, float)):
            n = int(Decimal(str(v)).quantize(Decimal(1), rounding=decimal.ROUND_HALF_EVEN if isinstance(v, float) else HALF_UP))
        else:
            text = str(v).strip()
            if re.fullmatch(r"[+-]?\d+", text):
                n = int(text)
            else:
                n = versions.text_to_int(text, version)          # 0x10, 0o17, 0b1, 1_000 from 16 on
                if n is None:
                    raise errors.InvalidTextRepresentation(f'invalid input syntax for type integer: "{v}"')
        if not -2 ** bits <= n < 2 ** bits:
            raise errors.NumericValueOutOfRange({15: "smallint", 31: "integer", 63: "bigint"}.get(bits, "integer") + " out of range")
        return n

    def to_numeric(v):
        if v is None or isinstance(v, (int, float)):
            return v
        text = str(v).strip()
        if not re.fullmatch(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?", text):
            n = versions.text_to_int(text, version)                  # 0x1F, 0o17, 0b1 from 16 on
            if n is not None:
                return n if abs(n) < 2 ** 63 else float(n)
            if version >= 16 and re.fullmatch(r"[+-]?\d+(_\d+)*(\.\d+(_\d+)*)?([eE][+-]?\d+)?", text):
                text = text.replace("_", "")
            else:
                raise errors.InvalidTextRepresentation(f'invalid input syntax for type numeric: "{v}"')
        return float(text) if ("." in text or "e" in text.lower() or abs(int(text)) >= 2 ** 63) else int(text)

    def to_bool(v):
        if v is None or isinstance(v, int):
            return v if v is None else int(bool(v))
        text = str(v).strip().lower()
        if text in ("t", "true", "y", "yes", "on", "1"):
            return 1
        if text in ("f", "false", "n", "no", "off", "0"):
            return 0
        raise errors.InvalidTextRepresentation(f'invalid input syntax for type boolean: "{v}"')

    def to_date(v):
        if v is None:
            return None
        text = str(v).strip()
        if text.lower() in ("infinity", "-infinity"):
            return text.lower()
        if text.lower() == "epoch":
            return "1970-01-01"
        m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})([ T].*)?", text)
        if not m:
            raise errors.InvalidDatetimeFormat(f'invalid input syntax for type date: "{v}"')
        try:
            return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
        except ValueError:
            raise errors.DatetimeFieldOverflow(f'date/time field value out of range: "{v}"') from None

    def to_timestamp(v, zoned=False):
        if v is None:
            return None
        text = str(v).strip()
        if text.lower() in ("infinity", "-infinity"):
            return text.lower()
        if text.lower() == "epoch":
            return "1970-01-01 00:00:00"
        m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:[ T](\d{1,2}):(\d{2})(?::(\d{2})(\.\d+)?)?)?"
                         r"\s*(Z|UTC|[+-]\d{1,2}(?::?\d{2})?)?", text)
        if not m:
            raise errors.InvalidDatetimeFormat(f'invalid input syntax for type timestamp{" with time zone" if zoned else ""}: "{v}"')
        try:
            y, mo, d, h, mi, s, frac, zone = m.groups()
            next_day = int(h or 0) == 24 and not int(mi or 0) and not int(s or 0)       # 24:00:00 is the next midnight
            dt = datetime.datetime(int(y), int(mo), int(d), 0 if next_day else int(h or 0), int(mi or 0), int(s or 0),
                                   int(round(float(frac or 0) * 1e6))) + datetime.timedelta(days=1 if next_day else 0)
            if zoned and zone and zone not in ("Z", "UTC"):          # stored in UTC, the session's time zone
                sign = -1 if zone[0] == "-" else 1
                parts = zone[1:].replace(":", "")
                hours, minutes = (int(parts[:-2]), int(parts[-2:])) if len(parts) > 2 else (int(parts), 0)
                if hours > 15 or minutes > 59:
                    raise errors.Error(f'time zone displacement out of range: "{v}"', "22009")
                dt -= sign * datetime.timedelta(hours=hours, minutes=minutes)
        except ValueError:
            raise errors.DatetimeFieldOverflow(f'date/time field value out of range: "{v}"') from None
        return _text(dt)

    def at_time_zone(v, zone, kind):
        if v is None or zone is None:
            return None
        try:
            tz = datetime.timezone.utc if str(zone).upper() in ("UTC", "Z", "GMT") else modern.zone_info(str(zone))
        except Exception:
            raise errors.Error(f'time zone "{zone}" not recognized', "22023") from None
        dt = _stamp(to_timestamp(v))
        if kind == "timestamptz":                               # the wall clock of that zone
            return _text(dt.replace(tzinfo=datetime.timezone.utc).astimezone(tz).replace(tzinfo=None))
        return _text(dt.replace(tzinfo=tz).astimezone(datetime.timezone.utc).replace(tzinfo=None))

    fn("ascii", 1, lambda s: None if s is None else (ord(str(s)[0]) if str(s) else 0))
    fn("chr", 1, lambda n: None if n is None else chr(int(n)))

    def overlay(s, new, start, count=None):
        if s is None or new is None or start is None:
            return None
        s, new, start = str(s), str(new), int(start)
        count = len(new) if count is None else int(count)
        return s[:start - 1] + new + s[start - 1 + count:]
    fn("pg_overlay", 3, overlay)
    fn("pg_overlay", 4, overlay)
    for name_ in ("justify_days", "justify_hours", "justify_interval"):   # intervals are kept as seconds here:
        fn(name_, 1, lambda v: v)                                         # the same length, shown the same way
    fn("pg_at_time_zone", 3, at_time_zone)
    modern.install(fn, version)
    fn("pg_to_timestamptz", 1, lambda v: to_timestamp(v, True))
    fn("pg_num15", 1, lambda v: float(format(v, ".15g")) if isinstance(v, float) else v)

    def to_text(v, kind):
        if v is None:
            return None
        if kind == "bool":
            return "true" if v else "false"
        if kind == "interval" and isinstance(v, (int, float)):
            return modern.interval_text(float(v))
        if kind == "timestamptz" and isinstance(v, str) and v not in ("infinity", "-infinity"):
            return v + "+00"                         # the session's time zone is UTC
        if isinstance(v, float) and v == int(v) and kind == "int":
            return str(int(v))
        return str(v)

    def date_add(d, n):
        return None if d is None or n is None else (_date(d) + datetime.timedelta(days=int(n))).isoformat()

    def date_diff(a, b):
        return None if a is None or b is None else (_date(a) - _date(b)).days

    def interval(text: str) -> tuple:
        """(months, timedelta) of an interval literal such as '1 month 2 days' or '3 hours'."""
        months, delta = 0, datetime.timedelta()
        for num, unit in re.findall(r"([+-]?\d+(?:\.\d+)?)\s*([a-zA-Z]+)", str(text)):
            n, u = float(num), unit.lower().rstrip("s")
            if u in ("year", "yr", "y"):
                months += int(n * 12)
            elif u in ("month", "mon"):
                months += int(n)
            elif u in ("week", "w"):
                delta += datetime.timedelta(weeks=n)
            elif u in ("day", "d"):
                delta += datetime.timedelta(days=n)
            elif u in ("hour", "hr", "h"):
                delta += datetime.timedelta(hours=n)
            elif u in ("minute", "min", "m"):
                delta += datetime.timedelta(minutes=n)
            elif u in ("second", "sec"):
                delta += datetime.timedelta(seconds=n)
            else:
                raise errors.InvalidDatetimeFormat(f'invalid input syntax for type interval: "{text}"')
        m = re.fullmatch(r"\s*(\d+):(\d{2})(?::(\d{2}))?\s*", str(text))
        if m:
            delta += datetime.timedelta(hours=int(m.group(1)), minutes=int(m.group(2)), seconds=int(m.group(3) or 0))
        if re.search(r"(?i)\bago\b", str(text)):          # 'ago' turns the whole interval around
            months, delta = -months, -delta
        return months, delta

    def add_interval(v, text, sign=1):
        if v is None or text is None:
            return None
        months, delta = interval(text)
        dt = _stamp(v)
        total = dt.year * 12 + dt.month - 1 + sign * months
        year, month = divmod(total, 12)
        last = [31, 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month]
        dt = dt.replace(year=year, month=month + 1, day=min(dt.day, last)) + sign * delta
        return _text(dt)

    def extract(part, v):
        if v is None:
            return None
        p = str(part).lower()
        if isinstance(v, (int, float)):         # an interval, kept as seconds
            total = float(v)
            rest = abs(total) % 86400
            sign = -1 if total < 0 else 1
            return {"epoch": total, "day": sign * int(abs(total) // 86400), "hour": sign * int(rest // 3600),
                    "minute": sign * int(rest % 3600 // 60), "second": sign * (rest % 60)}.get(p)
        m = re.fullmatch(r"(\d{1,2}):(\d{2})(?::(\d{2})(\.\d+)?)?", str(v).strip())
        if m:                                   # a time of day
            h, mi, sec, frac = m.groups()
            return {"hour": int(h), "minute": int(mi), "second": int(sec or 0) + float(frac or 0),
                    "epoch": int(h) * 3600 + int(mi) * 60 + int(sec or 0) + float(frac or 0)}.get(p)
        dt = _stamp(v)
        if p == "year":
            return dt.year
        if p == "month":
            return dt.month
        if p == "day":
            return dt.day
        if p == "hour":
            return dt.hour
        if p == "minute":
            return dt.minute
        if p == "second":
            return dt.second + dt.microsecond / 1e6
        if p == "dow":
            return (dt.weekday() + 1) % 7
        if p == "isodow":
            return dt.weekday() + 1
        if p == "doy":
            return dt.timetuple().tm_yday
        if p == "quarter":
            return (dt.month - 1) // 3 + 1
        if p == "week":
            return dt.isocalendar()[1]
        if p == "epoch":
            return dt.replace(tzinfo=datetime.timezone.utc).timestamp()
        raise errors.FeatureNotSupported(f'unit "{part}" not supported')

    def date_trunc(unit, v):
        if v is None:
            return None
        dt, u = _stamp(v), str(unit).lower()
        if u == "year":
            dt = dt.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
        elif u == "quarter":
            dt = dt.replace(month=(dt.month - 1) // 3 * 3 + 1, day=1, hour=0, minute=0, second=0, microsecond=0)
        elif u == "month":
            dt = dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        elif u == "week":
            dt = (dt - datetime.timedelta(days=dt.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        elif u == "day":
            dt = dt.replace(hour=0, minute=0, second=0, microsecond=0)
        elif u == "hour":
            dt = dt.replace(minute=0, second=0, microsecond=0)
        elif u == "minute":
            dt = dt.replace(second=0, microsecond=0)
        elif u == "second":
            dt = dt.replace(microsecond=0)
        else:
            raise errors.FeatureNotSupported(f'unit "{unit}" not recognized for type timestamp')
        return _text(dt)

    def age(a, b):
        """Seconds of age(a, b) as psycopg returns the interval: months count 30 days."""
        if a is None or b is None:
            return None
        x, y = _stamp(a), _stamp(b)
        sign = 1
        if x < y:
            x, y, sign = y, x, -1
        months = (x.year - y.year) * 12 + x.month - y.month
        days = x.day - y.day
        if days < 0:
            months -= 1
            first_next = (y.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)
            days += (first_next - datetime.timedelta(days=1)).day        # PostgreSQL borrows the days of the earlier date's month
        rest = (x - x.replace(hour=0, minute=0, second=0, microsecond=0)) - (y - y.replace(hour=0, minute=0, second=0, microsecond=0))
        return sign * ((months * 30 + days) * 86400 + rest.total_seconds())

    def round_(v, n=0):
        if v is None or n is None:
            return None
        d = Decimal(format(v, ".15g") if isinstance(v, float) else str(v)).quantize(Decimal(1).scaleb(-int(n)), rounding=HALF_UP)
        return float(d) if int(n) > 0 else int(d)

    def trunc(v, n=0):
        if v is None:
            return None
        d = Decimal(format(v, ".15g") if isinstance(v, float) else str(v)).quantize(Decimal(1).scaleb(-int(n or 0)), rounding=decimal.ROUND_DOWN)
        return float(d) if n else int(d)

    def greatest(*a):
        vals = [x for x in a if x is not None]
        return max(vals) if vals else None

    def least(*a):
        vals = [x for x in a if x is not None]
        return min(vals) if vals else None

    def lpad(s, n, fill=" "):
        if s is None or n is None:
            return None
        s, n = str(s), int(n)
        return s[:n] if len(s) >= n else ((fill * n)[:n - len(s)] + s if fill else s)

    def rpad(s, n, fill=" "):
        if s is None or n is None:
            return None
        s, n = str(s), int(n)
        return s[:n] if len(s) >= n else (s + (fill * n)[:n - len(s)] if fill else s)

    def split_part(s, sep, n):
        if s is None or sep is None or n is None:
            return None
        parts = str(s).split(str(sep)) if sep != "" else [str(s)]
        n = int(n)
        if n == 0:
            raise errors.DataError("field position must not be zero", "22023")
        return (parts[n - 1] if 0 < n <= len(parts) else parts[n] if -len(parts) <= n < 0 else "")

    def strftime(v, fmt):
        if v is None or fmt is None:
            return None
        dt = _stamp(v)
        words = {"Month": dt.strftime("%B").ljust(9), "MONTH": dt.strftime("%B").upper().ljust(9), "Mon": dt.strftime("%b"),
                 "MON": dt.strftime("%b").upper(), "Day": dt.strftime("%A").ljust(9), "Dy": dt.strftime("%a"),
                 "DY": dt.strftime("%a").upper(), "DDD": f"{dt.timetuple().tm_yday:03d}", "Q": str((dt.month - 1) // 3 + 1)}
        fmt = re.sub(r"(?<![%A-Za-z])(Month|MONTH|Mon|MON|Day|Dy|DY|DDD|Q)(?![A-Za-z])", lambda m: words[m.group(1)].replace("%", "%%"), fmt)
        return dt.strftime(fmt)

    def to_time(v):
        if v is None:
            return None
        text = str(v).strip()
        m = re.search(r"(\d{1,2}):(\d{2})(?::(\d{2})(\.\d+)?)?", text)
        if not m:
            if re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", text):
                return "00:00:00"
            raise errors.InvalidDatetimeFormat(f'invalid input syntax for type time: "{v}"')
        h, mi, sec, frac = m.groups()
        if int(h) > 24 or int(mi) > 59 or int(sec or 0) > 59:
            raise errors.DatetimeFieldOverflow(f'date/time field value out of range: "{v}"')
        return f"{int(h):02d}:{mi}:{sec or '00'}" + (frac.rstrip("0") if frac and frac.strip(".0") else "")

    fn("pg_to_time", 1, to_time)

    def left(s, n):
        return None if s is None or n is None else (str(s)[:int(n)] if int(n) >= 0 else str(s)[:int(n)] if int(n) else "")

    def right(s, n):
        if s is None or n is None:
            return None
        s, n = str(s), int(n)
        return s[-n:] if n > 0 else s[-n:] if n < 0 else ""

    fn("pg_div", 3, div)

    number = numerics.number

    def div_exact(a, b, scale):
        """A numeric quotient as PostgreSQL keeps it: rounded to its own scale, exactly ('=' marks exact text)."""
        if a is None or b is None:
            return None
        if number(b) == 0:
            raise errors.DivisionByZero("division by zero")
        from .engine import quotient_scale
        with decimal.localcontext() as ctx:
            ctx.prec = 80
            q = number(a) / number(b)
            return "=" + str(q.quantize(Decimal(1).scaleb(-quotient_scale(q, int(scale))),
                                        rounding=decimal.ROUND_HALF_UP))

    def num_add(a, b, sign):
        if a is None or b is None:
            return None
        with decimal.localcontext() as ctx:
            ctx.prec = 80
            return "=" + str(number(a) + number(b) if sign > 0 else number(a) - number(b))

    fn("pg_div_exact", 3, div_exact)
    fn("pg_num_add", 3, num_add)

    def numeric_order(x, y):
        try:
            a, b = number(x), number(y)
        except (decimal.InvalidOperation, ValueError):
            return (x > y) - (x < y)
        return (a > b) - (a < b)
    db.create_collation("pg_numeric", numeric_order)
    fn("pg_mod", 2, mod)
    def to_int_numeric(v):
        if isinstance(v, float):
            n = int(Decimal(repr(v)).quantize(Decimal(1), rounding=HALF_UP))      # numeric to integer: half away from zero
            if abs(n) >= 2 ** 31:
                raise errors.NumericValueOutOfRange("integer out of range")
            return n
        return to_int(v)

    def round_even(v):
        return None if v is None else float(Decimal(repr(float(v))).quantize(Decimal(1), rounding=decimal.ROUND_HALF_EVEN))

    def substring(s, start, length):
        if s is None or start is None:
            return None
        s, start = str(s), int(start)
        end = len(s) if length is None else start + int(length) - 1
        if length is not None and int(length) < 0:
            raise errors.DataError("negative substring length not allowed", "22011")
        return s[max(start, 1) - 1:max(end, 0)]

    def concat_ws(sep, *a):
        return None if sep is None else str(sep).join(to_text(x, "") for x in a if x is not None)

    def ts_diff(a, b):
        return None if a is None or b is None else (_stamp(a) - _stamp(b)).total_seconds()

    fn("pg_to_int_n", 1, to_int_numeric)
    fn("pg_round_even", 1, round_even)
    fn("pg_substring", 3, substring)
    fn("pg_concat_ws", -1, concat_ws)
    fn("pg_ts_diff", 2, ts_diff)

    def _seconds(v):
        h, m, rest = str(v).split(":")
        return int(h) * 3600 + int(m) * 60 + float(rest)

    def time_diff(a, b):
        return None if a is None or b is None else _seconds(a) - _seconds(b)

    def time_add(v, text, sign=1):
        """TIME plus or minus an INTERVAL: the clock wraps around midnight."""
        if v is None or text is None:
            return None
        _, delta = interval(text)
        total = (_seconds(v) + sign * delta.total_seconds()) % 86400
        h, rem = divmod(total, 3600)
        m, sec = divmod(rem, 60)
        whole = int(sec)
        frac = sec - whole
        return f"{int(h):02d}:{int(m):02d}:{whole:02d}" + (f"{frac:.6f}"[1:].rstrip("0") if frac else "")

    fn("pg_time_diff", 2, time_diff)
    fn("pg_time_add", 2, time_add)
    fn("pg_time_sub", 2, lambda v, t: time_add(v, t, -1))
    fn("pg_to_int", 1, to_int)
    fn("pg_to_bigint", 1, lambda v: to_int(v, 63))
    fn("pg_to_smallint", 1, lambda v: to_int(v, 15))
    fn("pg_to_numeric", 1, to_numeric)
    def to_float(v):
        if isinstance(v, str) and v.strip().lower() == "nan":
            return "NaN"                                  # SQLite keeps no NaN; the text stands for it
        if isinstance(v, str) and v.strip().lower() in ("infinity", "+infinity", "-infinity", "inf", "+inf", "-inf"):
            return float(v.strip().lower().replace("infinity", "inf"))
        return None if v is None else float(to_numeric(v))
    fn("pg_to_float", 1, to_float)
    fn("pg_to_bool", 1, to_bool)
    fn("pg_to_date", 1, to_date)
    fn("pg_to_timestamp", 1, to_timestamp)
    fn("pg_to_text", 2, to_text)
    fn("pg_date_add", 2, date_add)
    fn("pg_date_diff", 2, date_diff)
    fn("pg_add_interval", 2, add_interval)
    fn("pg_sub_interval", 2, lambda v, t: add_interval(v, t, -1))
    fn("pg_extract", 2, extract)
    fn("pg_date_trunc", 2, date_trunc)
    fn("pg_age", 2, age)
    fn("pg_round", 1, round_)
    fn("pg_round", 2, round_)
    fn("pg_trunc", 1, trunc)
    fn("pg_trunc", 2, trunc)
    fn("pg_ceil", 1, lambda v: None if v is None else int(Decimal(str(v)).to_integral_value(rounding=decimal.ROUND_CEILING)))
    fn("pg_floor", 1, lambda v: None if v is None else int(Decimal(str(v)).to_integral_value(rounding=decimal.ROUND_FLOOR)))
    fn("pg_greatest", -1, greatest)
    fn("pg_least", -1, least)
    fn("pg_concat", -1, lambda *a: "".join(to_text(x, "") for x in a if x is not None))
    fn("pg_strftime", 2, strftime)
    fn("power", 2, lambda a, b: None if a is None or b is None else float(a) ** float(b))
    fn("regexp", 2, lambda pattern, s: None if s is None or pattern is None else int(re.search(pattern, str(s)) is not None))
    fn("pg_iregexp", 2, lambda pattern, s: None if s is None or pattern is None else int(re.search(pattern, str(s), re.I) is not None))
    fn("pg_left", 2, left)
    fn("pg_right", 2, right)
    fn("lpad", 2, lpad)
    fn("lpad", 3, lpad)
    fn("rpad", 2, rpad)
    fn("rpad", 3, rpad)
    fn("initcap", 1, lambda s: None if s is None else re.sub(r"[A-Za-z0-9]+", lambda m: m.group().capitalize(), str(s)))
    fn("split_part", 3, split_part)
    fn("reverse", 1, lambda s: None if s is None else str(s)[::-1])
    fn("repeat", 2, lambda s, n: None if s is None or n is None else str(s) * max(0, int(n)))
    fn("strpos", 2, lambda s, sub: None if s is None or sub is None else str(s).find(str(sub)) + 1)
    fn("char_length", 1, lambda s: None if s is None else len(str(s)))
    fn("btrim", 1, lambda s: None if s is None else str(s).strip(" "))
    fn("btrim", 2, lambda s, c: None if s is None or c is None else str(s).strip(str(c)))
    fn("md5", 1, lambda s: None if s is None else __import__("hashlib").md5(str(s).encode()).hexdigest())
    fn("starts_with", 2, lambda s, p: None if s is None or p is None else int(str(s).startswith(str(p))))



    def like_pattern(p):
        if isinstance(p, str) and (len(p) - len(p.rstrip("\\"))) % 2 == 1:
            raise errors.DataError("LIKE pattern must not end with escape character", "22025")
        return p

    fn("pg_like_pattern", 1, like_pattern)

    def series_step(step):
        if step == 0:
            raise errors.Error("step size cannot equal zero", "22023")
        return step

    fn("pg_series_step", 1, series_step)

    def int_range(v, bits):
        if v is None:
            return None
        if isinstance(v, float) or not -2 ** bits <= v < 2 ** bits:
            raise errors.NumericValueOutOfRange({15: "smallint", 31: "integer", 63: "bigint"}[bits] + " out of range")
        return v

    fn("pg_int_range", 2, int_range)
    if sqlite3.sqlite_version_info < (3, 43):       # built in from then on
        fn("octet_length", 1, lambda v: None if v is None else len(str(v).encode()))
    fn("bit_length", 1, lambda v: None if v is None else len(str(v).encode()) * 8)
    fn("pg_to_char", 3, lambda v, fmt, kind: to_char(v, fmt, kind))

    class SumBig:
        """sum over bigint is numeric in PostgreSQL: it does not overflow."""

        def __init__(self):
            self.total, self.seen = 0, False

        def step(self, v):
            if v is not None:
                self.total, self.seen = self.total + int(v), True

        def finalize(self):
            if not self.seen:
                return None
            return self.total if -2 ** 63 <= self.total < 2 ** 63 else str(self.total)

    db.create_aggregate("pg_sum_big", 1, SumBig)

    class AvgInt:
        """avg over integers: numeric, the exact quotient (written as text so no float rounds it)."""

        def __init__(self):
            self.total, self.n = 0, 0

        def step(self, v):
            if v is not None:
                self.total, self.n = self.total + int(v), self.n + 1

        def finalize(self):
            if not self.n:
                return None
            if abs(self.total) < 2 ** 53:              # a float compares as a number; its exact value is recovered
                return self.total / self.n             # from the fraction when the result is shown
            with decimal.localcontext() as ctx:
                ctx.prec = 60
                return str(Decimal(self.total) / Decimal(self.n))

    db.create_aggregate("pg_avg_int", 1, AvgInt)
    install_ordered(db)
    jsonb.install(db, fn)

    def to_uuid(v):
        if v is None:
            return None
        text = str(v).strip().lower()
        if text.startswith("{") and text.endswith("}"):
            text = text[1:-1]
        digits = text.replace("-", "")
        if not re.fullmatch(r"[0-9a-f]{32}", digits):
            raise errors.InvalidTextRepresentation(f'invalid input syntax for type uuid: "{v}"')
        return "-".join((digits[:8], digits[8:12], digits[12:16], digits[16:20], digits[20:]))

    fn("pg_uuid", 1, to_uuid)

    class Scalar:
        """The one value of a subquery used as an expression; a second row is an error in PostgreSQL."""

        def __init__(self):
            self.count, self.value = 0, None

        def step(self, value):
            self.count += 1
            if self.count > 1:
                fail(errors.Error("more than one row returned by a subquery used as an expression", "21000"))
            self.value = value

        def finalize(self):
            return self.value

    db.create_aggregate("pg_scalar", 1, Scalar)


    db.create_function("pg_array", -1, lambda *items: json.dumps(list(items)), deterministic=True)
    fn("pg_array_length", 1, lambda a: None if a is None else (len(json.loads(a)) or None))

    # arrays (kept as JSON lists): subscripts, operators and functions, as recorded on 15/16/17 (features_0_5.json)
    def items(a):
        return None if a is None else json.loads(a)

    def get(a, i):
        a = items(a)
        if a is None or i is None or not 1 <= int(i) <= len(a):
            return None
        x = a[int(i) - 1]
        return json.dumps(x) if isinstance(x, (list, dict)) else x

    def contains(a, b):
        a, b = items(a), items(b)
        if a is None or b is None:
            return None
        return int(all(x is not None and x in a for x in b))

    def overlaps(a, b):
        a, b = items(a), items(b)
        if a is None or b is None:
            return None
        return int(any(x is not None and x in a for x in b))

    def any_equal(x, a):
        a = items(a)
        if a is None:
            return None
        if not a:                                     # nothing equals anything in an empty array, NULL neither
            return 0
        if x is not None and any(y == x or str(y) == str(x) for y in a if y is not None):
            return 1
        return None if x is None or None in a else 0

    def append(a, x):
        return json.dumps((items(a) or []) + [x])

    def remove(a, x):
        a = items(a)
        return None if a is None else json.dumps([y for y in a if not (y == x or (x is None and y is None))])

    def position(a, x):
        a = items(a)
        if a is None:
            return None
        return next((i for i, y in enumerate(a, 1) if y == x or (y is not None and x is not None and str(y) == str(x))), None)

    def to_string(a, sep, null=None):
        a = items(a)
        if a is None or sep is None:
            return None
        def shown(y):
            return ("t" if y else "f") if isinstance(y, bool) else str(y)
        return sep.join(shown(y) if y is not None else null for y in a if y is not None or null is not None)

    def concat(a, b):
        if a is None or b is None:
            return b if a is None else a
        return json.dumps(items(a) + items(b))

    def prepend(a, x):
        return json.dumps([x] + (items(a) or []))

    def positions(a, x):
        a = items(a)
        if a is None:
            return None
        return json.dumps([i for i, y in enumerate(a, 1) if (y is None and x is None) or
                           (y is not None and x is not None and (y == x or str(y) == str(x)))])

    def all_ne(x, a):
        a = items(a)
        if a is None:
            return None
        if not a:
            return 1
        if x is not None and any(y is not None and (y == x or str(y) == str(x)) for y in a):
            return 0
        return None if x is None or None in a else 1

    def sortkey(a):
        """A text that sorts as PostgreSQL sorts arrays: element by element, a shorter prefix first, NULL last."""
        a = items(a)
        if a is None:
            return None
        parts = []
        for y in a:
            if y is None:
                parts.append("\x03")
            elif isinstance(y, bool):
                parts.append("\x01" + ("1" if y else "0"))
            elif isinstance(y, (int, float)):
                parts.append("\x01" + format(Decimal(str(y)) + Decimal(10) ** 18, "040.10f"))   # exact: no float
            else:
                parts.append("\x02" + str(y))
        return "\x00".join(parts)

    fn("pg_array_all_ne", 2, all_ne)
    fn("pg_array_sortkey", 1, sortkey)
    fn("pg_array_prepend", 2, prepend)
    fn("pg_array_positions", 2, positions)
    fn("pg_array_get", 2, get)
    fn("pg_array_contains", 2, contains)
    fn("pg_array_overlaps", 2, overlaps)
    fn("pg_array_any", 2, any_equal)
    fn("pg_array_append", 2, append)
    fn("pg_array_remove", 2, remove)
    fn("pg_array_position", 2, position)
    fn("pg_array_to_string", 2, to_string)
    fn("pg_array_to_string", 3, to_string)

    def to_string_bool(a, sep, null=None):
        a = items(a)
        return None if a is None else to_string(json.dumps([None if y is None else bool(y) for y in a]), sep, null)
    fn("pg_array_to_string_bool", 2, to_string_bool)
    fn("pg_array_to_string_bool", 3, to_string_bool)
    fn("pg_array_concat", 2, concat)
    from . import srf
    fn("pg_srf_arg", 2, srf.arg)
    fn("pg_srf_value", 2, srf.value)
    fn("pg_srf_text", 2, srf.text)
    fn("pg_cardinality", 1, lambda a: None if a is None else len(json.loads(a)))

    class BoolAgg:
        def __init__(self):
            self.seen, self.all, self.any = False, True, False

        def step(self, value):
            if value is not None:
                self.seen = True
                self.all = self.all and bool(value)
                self.any = self.any or bool(value)

    class BoolAnd(BoolAgg):
        def finalize(self):
            return int(self.all) if self.seen else None

    class BoolOr(BoolAgg):
        def finalize(self):
            return int(self.any) if self.seen else None

    db.create_aggregate("pg_bool_and", 1, BoolAnd)
    db.create_aggregate("pg_bool_or", 1, BoolOr)

    def collate(a: str, b: str) -> int:
        """An approximation of the en_US collation of the official image: letters without case first."""
        ka, kb = (a.casefold(), a.swapcase()), (b.casefold(), b.swapcase())
        return (ka > kb) - (ka < kb)

    db.create_collation("pg_locale", collate)
